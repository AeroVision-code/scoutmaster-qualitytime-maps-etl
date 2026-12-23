"""
Which WDVI layer is the harvest variation map of each calendar, read once per run.

The API gives them per project (GET /projects/{projectId}/variation-layers). Every step of the task uses the same
answer; a reference the task sets itself is updated here too. When that route fails (an API version without it, or an
error), the calendars of that project are read one by one, each at most once, and only when a step asks for them.
"""


def current_year_calendars(calendars, year):
    """
    The calendars of this season: harvested, or to be harvested, in `year` or later. A crop that grows past New Year
    has its harvest in the next year, so it stays in. `season` is the harvest year; without one a calendar stays in.

    Args:
        calendars (pandas.DataFrame): Calendars of the API, with their `season`.
    """
    if "season" not in calendars:
        return calendars
    return calendars[calendars["season"].isna() | (calendars["season"] >= year)]


class VariationReferences:
    """The references {cultivation_id, layer_id, created_at, updated_at} by calendar id."""

    def __init__(self, sm_api, project_ids, log=print):
        self.sm = sm_api
        self.log = log
        self._known = {}           # calendar id → reference, or None: has no variation map
        self._complete = set()     # projects read in one request
        for project_id in project_ids:
            try:
                rows = sm_api.project_variation_layers(project_id)
                references = {int(r["cultivation_id"]): r for r in rows}
            except Exception as e:
                log(f"   ⚠️ variation maps of project {project_id} not readable in one request, "
                    f"reading them per calendar: {e}")
                continue
            self._known.update(references)
            self._complete.add(project_id)

    def get(self, calendar_id, project_id=None):
        """The calendar's reference, or None. Without a project (or when it could not be read) it asks per calendar."""
        calendar_id = int(calendar_id)
        if calendar_id in self._known:
            return self._known[calendar_id]
        if project_id in self._complete:
            return None
        try:
            reference = self.sm.cultivations_variation_layer(calendar_id)
        except Exception as e:
            self.log(f"   ⚠️ could not read the variation map reference: {e}")
            return None
        reference = reference if isinstance(reference, dict) and reference.get("layer_id") else None
        self._known[calendar_id] = reference
        return reference

    def set(self, calendar_id, layer_id):
        """Point the calendar to a WDVI layer and remember it. Raises when the API refuses."""
        self._known[int(calendar_id)] = self.sm.cultivations_set_variation_layer(calendar_id, layer_id)
