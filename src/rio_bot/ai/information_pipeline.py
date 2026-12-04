"""Classify information needs, retrieve lore, and decide evidence/search routing."""

from .ambient_weather import CURRENT_AMBIENT_WEATHER, AmbientWeatherCache
from .contextual_routing import is_local_followup, local_area_answer
from .freshness import FreshnessMode, is_live_domain, is_local_recommendation, local_area
from .information_evidence import search_mode
from .information_plan import InformationPlan
from .information_routing import (
    InformationRoute,
    classify_information_request,
    looks_like_relation_or_event_question,
    looks_like_world_fact_question,
)
from .request_assembly import RequestAssembler
from .routing_plan import RoutingPlan
from .rp_output_policy import ProvenanceMode, provenance_mode
from .search_receipt import SearchOutcome, is_search_audit, search_audit_reply
from .self_profile_lore import fallback_references


class InformationPipeline(RequestAssembler):
    """Resolve information/evidence decisions before final request assembly."""

    def __init__(self, settings, client=None):
        super().__init__(settings, client=client)
        self.ambient_weather = AmbientWeatherCache()

    @staticmethod
    def _looks_like_relation_or_event_question(content: str) -> bool:
        return looks_like_relation_or_event_question(content)

    @classmethod
    def _looks_like_world_fact_question(cls, content: str) -> bool:
        return looks_like_world_fact_question(content)

    def lore_references(self, content: str) -> list[dict]:
        request = classify_information_request(content)
        references = super().lore_references(request.lore_query)
        if not request.self_profile:
            return references
        existing = {str(row.get("reference", "")) for row in references}
        return [
            row
            for row in fallback_references(request.lore_query)
            if str(row.get("reference", "")) not in existing
        ] + references

    def _web_search_mode(self, content, references, freshness=None) -> str:
        return search_mode(
            None,
            references,
            enabled=self.settings.chat_web_search,
            default_location=getattr(self.settings, "runtime_default_location", ""),
        )

    def build_information_plan(self, routing: RoutingPlan) -> InformationPlan:
        """Resolve retrieval/search decisions once, before request assembly begins."""
        query = routing.routing_query
        if is_local_recommendation(routing.visible_content) or (
            (is_local_followup(routing.visible_content) or local_area_answer(routing.visible_content))
            and routing.expanded
            and is_local_recommendation(query)
        ):
            area = (
                local_area(routing.visible_content) or local_area(query)
                or getattr(self.settings, "runtime_default_location", "")
            )
            return InformationPlan(
                routing=routing,
                route=InformationRoute.WEB,
                references=(),
                freshness=FreshnessMode.REQUIRED,
                fact_question=False,
                search_mode="auto" if self.settings.chat_web_search else "none",
                provenance=ProvenanceMode.EXPLICIT_SOURCE,
                local_recommendation=True,
                local_area=area,
            )
        if is_local_recommendation(routing.anchor):
            query = routing.visible_content
        request = classify_information_request(query)
        references = self.lore_references(query)
        freshness = request.freshness
        fact_question = self._looks_like_world_fact_question(query) and not (
            freshness == FreshnessMode.REQUIRED and is_live_domain(query)
        )
        web_mode = self._web_search_mode(query, references, freshness)
        return InformationPlan(
            routing=routing,
            route=request.route,
            references=tuple(references),
            freshness=freshness,
            fact_question=fact_question,
            search_mode=web_mode,
            provenance=provenance_mode(query, web_search=web_mode != "none"),
        )

    async def answer(
        self,
        store,
        scope,
        name: str,
        content: str,
        public_context: list | None = None,
        channel_context: list | None = None,
        emoji_catalog: list | None = None,
        use_memory: bool = True,
        routing_plan: RoutingPlan | None = None,
        quoted_text: str = "",
        message_segments: list[dict[str, str]] | None = None,
        message_id: str | int | None = None,
    ) -> str:
        routing = routing_plan or RoutingPlan(content, content)
        if is_search_audit(routing.visible_content):
            previous = store.last_search_outcome(scope) if use_memory else None
            self.usage.record_search_outcome(SearchOutcome.NOT_RUN, "none")
            return search_audit_reply(previous)
        information = self.build_information_plan(routing)
        weather = None
        if information.route == InformationRoute.GENERAL:
            weather = await self.ambient_weather.current(self.settings)
        token = CURRENT_AMBIENT_WEATHER.set(weather)
        try:
            return await super().answer(
                store,
                scope,
                name,
                content,
                public_context=public_context,
                channel_context=channel_context,
                emoji_catalog=emoji_catalog,
                use_memory=use_memory,
                information_plan=information,
                quoted_text=quoted_text,
                message_segments=message_segments,
                message_id=message_id,
                replan=self.build_information_plan,
            )
        finally:
            CURRENT_AMBIENT_WEATHER.reset(token)


LLM = InformationPipeline

__all__ = ["LLM", "InformationPipeline"]
