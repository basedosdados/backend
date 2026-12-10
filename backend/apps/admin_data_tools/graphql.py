# -*- coding: utf-8 -*-
from graphene import Boolean, Int, List, Mutation, String

from .models import DisabledFlowSchedule


class CleanDanglingFlowSchedules(Mutation):
    """Delete DisabledFlowSchedule rows for deployments confirmed gone from Prefect.

    Called by the Prefect-side weekly cleanup flow
    (`pipelines.utils.clean_orphaned_deployments`) right after it deletes a
    batch of orphaned deployments — the caller already knows exactly which
    deployments it just deleted, so this takes that list as-is instead of
    re-deriving it from another full Prefect query (basedosdados/pipelines#2155).
    """

    class Arguments:
        flow_names = List(String, required=True)

    ok = Boolean()
    removed = Int()
    errors = List(String)

    def mutate(root, info, flow_names):
        if not info.context.user.is_staff:
            return CleanDanglingFlowSchedules(ok=False, removed=0, errors=["Permission denied"])
        removed, _ = DisabledFlowSchedule.objects.filter(flow_name__in=flow_names).delete()
        return CleanDanglingFlowSchedules(ok=True, removed=removed, errors=[])


class AdminDataToolsMutation:
    clean_dangling_flow_schedules = CleanDanglingFlowSchedules.Field()
