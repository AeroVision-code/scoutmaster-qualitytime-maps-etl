import pandas as pd


class Cultivations:
    def cultivations(self, project_id):
        endpoint = f"projects/{project_id}/calendars"
        params = {}
        if self.output_format in ["geojson", "gdf"]:
            params["output"] = "geojson"

        # Pass params to _get
        data = self._get(endpoint, params=params)
        return self._format_output(data)
    
    def cultivations_by_field(self, field_id):
        endpoint = f"fields/{field_id}/calendars"
        params = {}
        if self.output_format in ["geojson", "gdf"]:
            params["output"] = "geojson"

        # Pass params to _get
        data = self._get(endpoint, params=params)
        return self._format_output(data)

    def cultivations_create(self, field_id, cultivation_data):
        endpoint = f"fields/{field_id}/calendar"
        data = self._post(endpoint, cultivation_data)
        return self._format_output(data)
    
    def cultivations_tsum(self, cultivation_id):
        endpoint = f"calendars/{cultivation_id}/tsum"

        data = self._get(endpoint)
        if self.output_format == "json":
            return data
        elif self.output_format == "df":
            # Convert the 'tsum' list of dicts into a DataFrame
            df = pd.DataFrame(data['tsum'])

            # Optional: convert 'date' to datetime
            df['date'] = pd.to_datetime(df['date'])

            # Optional: add crop info as columns for context
            df['crop_name'] = data['crop']['name']
            df['variety_name'] = data['crop']['variety_name']
            df['field_id'] = data['field_id']
            
            return df


    def cultivations_variation_layer(self, cultivation_id):
        """The WDVI layer that is the harvest variation map of a calendar: {cultivation_id, layer_id, created_at,
        updated_at}, or None when it has none yet."""
        return self._get(f"calendars/{cultivation_id}/variation-layer")

    def project_variation_layers(self, project_id):
        """The harvest variation maps of every calendar in a project, in one request. Calendars without one are not
        in the list."""
        return self._get(f"projects/{project_id}/variation-layers")

    def cultivations_set_variation_layer(self, cultivation_id, layer_id):
        """Point a calendar to a WDVI layer of its field as its harvest variation map (admin client only). Making the
        reference the first time and changing it later are the same call; the same layer again changes nothing."""
        return self._put(f"calendars/{cultivation_id}/variation-layer", {"layer_id": int(layer_id)})
