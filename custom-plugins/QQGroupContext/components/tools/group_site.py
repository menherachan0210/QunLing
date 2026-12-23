import json

from langbot_plugin.api.definition.components.tool.tool import Tool
from langbot_plugin.api.proxies.query_based_api import QueryBasedAPIProxy
from pkg.errors import VisionError
from pkg.qq_actions import call
from pkg.site_context import prepare
from qunling.assets import AssetError


class GroupSite(Tool):
    async def call(self, params, session, query_id, query_uuid=None):
        evidence = None
        if isinstance(params, dict) and params.get("action") in ("edit", "code"):
            api = QueryBasedAPIProxy(query_id=query_id, query_uuid=query_uuid,
                                     plugin_runtime_handler=self.plugin.plugin_runtime_handler)
            try:
                params, evidence = await prepare(self.plugin, api, query_id, query_uuid, params)
            except (VisionError, AssetError) as error:
                return json.dumps({"status": "error", "site_reason": "needs_input",
                                   "error": str(error)}, ensure_ascii=False)
        return await call(self.plugin, {"operation": "group_site", "arguments": params},
                          query_id, query_uuid, catalog=False, site_evidence=evidence)
