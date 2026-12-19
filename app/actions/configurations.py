from datetime import datetime
from typing import List, Optional

from dateutil.parser import parse as parse_date
from pydantic import Field, SecretStr, root_validator, validator

from app.actions import AuthActionConfiguration, ExecutableActionMixin, PullActionConfiguration
from app.actions.client import Individual
from app.actions.core import (
    GenericActionConfiguration,
    InternalActionConfiguration,
    ReferenceActionConfiguration,
)
from app.services.utils import GlobalUISchemaOptions


def _reference(
    action: str,
    params: Optional[dict] = None,
    search: Optional[dict] = None,
    resolve: Optional[dict] = None,
) -> dict:
    """Build a gundi:reference ui_schema annotation (same shape as the helper
    in gundi-integration-inaturalist). The portal renders the annotated field
    as a live picker fed by this runner's reference action of that name.
    Deliberately does NOT set ui:widget: portals without reference support
    must keep rendering plain text fields. allow_free_text stays on so a raw
    Movebank ID can always be typed."""
    annotation = {
        "action": action,
        "target": "self",
        "params": params or {},
        "allow_free_text": True,
    }
    if search:
        annotation["search"] = search
    if resolve:
        annotation["resolve"] = resolve
    return annotation


# Typeahead contract: the portal sends the typed text as `q` once it is two
# characters long, and sends saved values as `ids` to get their labels back.
_SEARCH = {"param": "q", "min_chars": 2}
_RESOLVE = {"param": "ids"}


def _study_reference() -> dict:
    return _reference("list_studies", search=_SEARCH, resolve=_RESOLVE)


# The subject type Movebank observations have always carried.
DEFAULT_SUBJECT_TYPE = "unassigned"


def _blank_subject_type_is_the_default(cls, value):
    if isinstance(value, str):
        value = value.strip()
    return value or DEFAULT_SUBJECT_TYPE


class AuthenticateConfig(AuthActionConfiguration, ExecutableActionMixin):
    username: str
    password: SecretStr = Field(..., format="password")
    ui_global_options = GlobalUISchemaOptions(
        order=["username", "password"],
    )


class PullObservationsConfig(PullActionConfiguration):
    study_id: str = Field(
        ...,
        title="Movebank Study ID",
        description="ID of the Movebank study to pull observations from.",
    )
    maximum_lookback_hours: int = Field(
        24,
        title="Maximum Lookback (hours)",
        description=(
            "How far back to fetch events for an individual that has no saved state yet. "
            "Override this on a manual run to backfill historical data."
        ),
    )
    subject_type: str = Field(
        DEFAULT_SUBJECT_TYPE,
        title="Subject type",
        description=(
            "The EarthRanger subject type given to animals seen for the first time, for example elephant "
            "or cape_vulture. Defaults to unassigned. Animals already in EarthRanger keep their type."
        ),
    )

    _subject_type = validator("subject_type", pre=True, allow_reuse=True)(_blank_subject_type_is_the_default)

    @classmethod
    def ui_schema(cls, *args, **kwargs):
        base = super().ui_schema(*args, **kwargs)
        base["study_id"] = {**base.get("study_id", {}), "gundi:reference": _study_reference()}
        return base


class PullEventsForIndividualConfig(InternalActionConfiguration):
    """Config for the internal sub-action that pulls events for one individual."""
    study_id: str
    individual: Individual
    maximum_lookback_hours: int = 24
    subject_type: str = DEFAULT_SUBJECT_TYPE
    # The individual's Movebank event count when the study-level pull triggered
    # this run; a change lets the bird be pulled before its next due time.
    number_of_events_at_trigger: Optional[int] = None

    _subject_type = validator("subject_type", pre=True, allow_reuse=True)(_blank_subject_type_is_the_default)


def _with_study_and_individual_pickers(base: dict) -> dict:
    """Study and individuals are searchable pickers. The individuals
    lookup is scoped to the study chosen above it: '../study_id' climbs
    from the individual_ids array to the root config, and the portal
    holds the fetch until a study is set."""
    base["study_id"] = {**base.get("study_id", {}), "gundi:reference": _study_reference()}
    individual_ids = base.get("individual_ids", {})
    base["individual_ids"] = {**individual_ids, "items": {
        **individual_ids.get("items", {}),
        "gundi:reference": _reference(
            "list_individuals",
            params={"study_id": {"$data": "../study_id"}},
            search=_SEARCH,
            resolve=_RESOLVE,
        ),
    }}
    return base


# Executable, NOT scheduled — must not subclass PullActionConfiguration
# (that would register it for type-wide scheduling).
class BackfillConfig(GenericActionConfiguration, ExecutableActionMixin):
    """Back-fill historical Movebank data for a study."""
    study_id: str = Field(..., title="Movebank Study ID")
    individual_ids: Optional[List[str]] = Field(
        None,
        title="Individual IDs",
        description="Leave empty to backfill the whole study, or list specific individual IDs.",
    )
    start: str = Field(
        "all",
        title="Start",
        description="A start date (e.g. 2024-01-01) or 'all' to fetch from each individual's earliest record.",
    )
    backfill_max_concurrency: Optional[int] = Field(
        None,
        title="Max Concurrency",
        description="Individuals processed in parallel. Defaults to the service's BACKFILL_MAX_CONCURRENCY.",
        ge=1,
    )
    restart: bool = Field(
        False,
        title="Restart",
        description="Clear any existing job for these parameters and start over from the "
                    "beginning. Use to recover a stuck backfill. Only use on a stuck job: "
                    "clearing a healthy in-flight job can double-dispatch its remaining work.",
    )
    cancel: bool = Field(
        False,
        title="Cancel",
        description="Stop the active job for these parameters: nothing new is dispatched and "
                    "in-flight individuals stop at their next step. Submit with the SAME Study "
                    "ID, Individual IDs and Start as the running job. Data already sent is "
                    "kept; re-running the same backfill resumes where cancel stopped it.",
    )
    dry_run: bool = Field(
        False,
        title="Dry run (audit only)",
        description="Report which individuals would be backfilled and from what date, without "
                    "starting anything. Compares each individual's first Movebank record with "
                    "the coverage floor recorded by previous pulls and backfills.",
    )
    ui_global_options = GlobalUISchemaOptions(
        order=["study_id", "individual_ids", "start", "backfill_max_concurrency", "dry_run", "restart", "cancel"],
    )

    @classmethod
    def ui_schema(cls, *args, **kwargs):
        return _with_study_and_individual_pickers(super().ui_schema(*args, **kwargs))

    @validator("individual_ids")
    def _canonical_individual_ids(cls, value):
        # Canonical form: deduped and sorted. The job_id is hashed from these,
        # and execution filters with set(individual_ids) — so two spellings that
        # run identically (e.g. a pasted list with a repeat) must hash
        # identically, or a later cancel/restart won't target the running job.
        if not value:
            return value
        return sorted(set(value))

    @root_validator
    def _cancel_xor_restart(cls, values):
        if values.get("cancel") and values.get("restart"):
            raise ValueError("cancel and restart are mutually exclusive — pick one")
        if values.get("dry_run") and (values.get("cancel") or values.get("restart")):
            raise ValueError("dry_run only reports; it cannot be combined with cancel or restart")
        return values

    @validator("start")
    def _validate_start(cls, value):
        # A real date or the literal "all" — never let a typo silently become
        # full-history "all".
        if value.strip().lower() == "all":
            return "all"
        try:
            parse_date(value)
        except (ValueError, OverflowError, TypeError):
            raise ValueError("start must be a date (e.g. 2024-01-01) or 'all'")
        return value


# Executable, NOT scheduled — must not subclass PullActionConfiguration.
class RereadIndividualsConfig(GenericActionConfiguration, ExecutableActionMixin):
    """Re-read Movebank data from a date for listed individuals, on their next pull."""
    study_id: str = Field(..., title="Movebank Study ID")
    individual_ids: List[str] = Field(
        ...,
        title="Individual IDs",
        description="The individuals to re-read (1 to 50).",
        min_items=1,
        max_items=50,
    )
    # Declared before `start` so the start validator can see it.
    cancel: bool = Field(
        False,
        title="Cancel queued re-reads",
        description="Remove the queued re-read for the listed individuals instead of queuing one. "
                    "A re-read pauses an individual's regular pull until it finishes; cancelling "
                    "returns it to its regular pull. The start date is ignored.",
    )
    start: Optional[str] = Field(
        None,
        title="Start date",
        description="Re-read each individual's data from this date (e.g. 2026-12-01, UTC) up to "
                    "where its regular pull has reached. Records already delivered are sent again. "
                    "Required unless cancelling.",
    )
    ui_global_options = GlobalUISchemaOptions(order=["study_id", "individual_ids", "start", "cancel"])

    @classmethod
    def ui_schema(cls, *args, **kwargs):
        return _with_study_and_individual_pickers(super().ui_schema(*args, **kwargs))

    @root_validator(skip_on_failure=True)
    def _start_is_required_unless_cancelling(cls, values):
        if not values.get("cancel") and not values.get("start"):
            raise ValueError("start is required unless cancel is set")
        return values

    @validator("start", pre=True)
    def _start_is_a_date(cls, value, values):
        # Only the format is checked here; "in the past" is checked when the action runs.
        if values.get("cancel"):
            return None  # ignored when cancelling, whatever was typed
        if value is None or value == "":
            return None
        try:
            parse_date(value)
        except (ValueError, OverflowError, TypeError):
            raise ValueError("start must be a date or date and time, e.g. 2026-12-01 or 2026-12-01T06:00Z")
        return value


class BackfillEventsForIndividualConfig(InternalActionConfiguration):
    study_id: str
    individual: Individual
    job_id: str
    start: datetime
    end: datetime
    # Position of this step in the individual's chain. Each re-trigger publishes
    # step_seq + 1; the step claims its number in Redis before running, so a
    # duplicate Pub/Sub delivery of an already-started step is acked and skipped
    # instead of spawning a second, parallel chain. Absent on messages published
    # before this field existed, which the claim treats as the first step.
    step_seq: int = 0
    # The job run this step was dispatched under (set by the dispatch from the
    # job's seed). A cancel+resume or a restart re-seeds the same job id as a
    # new run; a step from the previous run that is still in Pub/Sub is
    # rejected by the claim instead of racing the new chain. Empty on messages
    # published before this field existed, which the claim does not check.
    run_id: str = ""


def _coerce_id_list(value):
    """Accept a list, a scalar or a comma-separated string and return a
    deduped list of ID strings in the order given, or None when empty. The
    portal sends a list; anything else must still never be a 422."""
    if value is None:
        return None
    items = value if isinstance(value, (list, tuple, set)) else [value]
    ids = []
    for item in items:
        for part in str(item).split(","):
            part = part.strip()
            if part and part not in ids:
                ids.append(part)
    return ids or None


class ListStudiesQuery(ReferenceActionConfiguration):
    """Reference query: Movebank studies the account can see, by typed search.

    Every param is optional: a widget that predates search support fetches
    with none and must get a clean empty answer, never a 422.
    """
    q: Optional[str] = Field(None, title="Search text")
    ids: Optional[List[str]] = Field(
        None,
        title="Study IDs",
        description="Saved values to label: returns these studies instead of searching.",
    )

    _coerce_ids = validator("ids", pre=True, allow_reuse=True)(_coerce_id_list)


class ListIndividualsQuery(ReferenceActionConfiguration):
    """Reference query: the individuals of one study, by typed search."""
    study_id: Optional[str] = Field(None, title="Movebank Study ID")
    q: Optional[str] = Field(None, title="Search text")
    ids: Optional[List[str]] = Field(
        None,
        title="Individual IDs",
        description="Saved values to label: returns these individuals instead of searching.",
    )

    _coerce_ids = validator("ids", pre=True, allow_reuse=True)(_coerce_id_list)

    @validator("study_id", pre=True)
    def _clean_study_id(cls, value):
        if value is None:
            return None
        return str(value).strip() or None
