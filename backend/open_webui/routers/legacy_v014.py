"""Explicit 0.14.x adapters for paths present before Runs and Machines."""

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIWebSocketRoute
from pydantic import ValidationError

from open_webui.routers import machines, system_model
from open_webui.utils.auth import get_admin_user, get_verified_user

router = APIRouter(include_in_schema=False)
router.include_router(machines.preview_router, prefix='/api/v1/terminals')
router.include_router(machines.templates_router, prefix='/api/v1/terminals/templates')
_MACHINE_PATHS = [
    '/',
    '/{server_id}/api/terminals/{session_id}',
    '/{server_id}/browser/view/{sid}/{ticket}/{kind}',
    '/{server_id}/browser/view/{sid}/{ticket}/{path:path}',
    '/{server_id}/chats/{chat_id}/{path:path}',
    '/{server_id}/desktop/audio',
    '/{server_id}/desktop/stream',
    '/{server_id}/events',
    '/{server_id}/execute',
    '/{server_id}/execute/{process_id}/status',
    '/{server_id}/files/download',
    '/{server_id}/files/image',
    '/{server_id}/{path:path}',
]
_GENERATION_PATHS = [
    '/auto/completions',
    '/emoji/completions',
    '/follow_up/completions',
    '/image_prompt/completions',
    '/moa/completions',
    '/queries/completions',
    '/tags/completions',
    '/title/completions',
]


def _legacy_names(config):
    return {key.replace('SYSTEM_MODEL', 'TASK_MODEL', 1): value for key, value in config.items()}


@router.get('/api/v1/tasks/config')
async def get_task_config(request: Request, user=Depends(get_verified_user)):
    return _legacy_names(await system_model.get_system_model_config(request, user))


@router.post('/api/v1/tasks/config/update')
async def update_task_config(request: Request, form_data: dict, user=Depends(get_admin_user)):
    current = await system_model.get_system_model_config(request, user)
    for key in ('TASK_MODEL', 'TASK_MODEL_EXTERNAL', 'TASK_MODEL_PARAMS'):
        if key in form_data:
            form_data.setdefault(key.replace('TASK_MODEL', 'SYSTEM_MODEL', 1), form_data.pop(key))
    try:
        model = system_model.SystemModelConfigForm.model_validate({**current, **form_data})
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from exc
    return _legacy_names(await system_model.update_system_model_config(request, model, user))


# Reuse endpoint dependencies and actor checks. New SSH and installation routes
# must never be exposed through legacy terminal paths.
for api, prefix, paths in (
    (machines.router, '/api/v1/terminals', _MACHINE_PATHS),
    (system_model.router, '/api/v1/tasks', _GENERATION_PATHS),
):
    for route in api.routes:
        if getattr(route, 'path', None) not in paths:
            continue
        if isinstance(route, APIWebSocketRoute):
            router.add_api_websocket_route(prefix + route.path, route.endpoint, dependencies=route.dependencies)
        else:
            router.add_api_route(
                prefix + route.path,
                route.endpoint,
                methods=route.methods,
                dependencies=route.dependencies,
                response_model=route.response_model,
                deprecated=True,
            )
