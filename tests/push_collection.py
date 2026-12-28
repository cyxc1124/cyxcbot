"""Test a single-page source with explicit original recipient evidence."""


async def stage_collected(dispatcher, request, **options):
    groups = [t.target_id for t in request.targets if t.target_type == "group"]
    users = [t.target_id for t in request.targets if t.target_type == "user"]
    context = await dispatcher.begin_collection(
        request.source_plugin, request.source_key, groups, users
    )
    return await dispatcher.stage_event(request, collection=context, **options)
