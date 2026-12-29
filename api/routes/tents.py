from fastapi import APIRouter, Depends, HTTPException, Request, Query

import app as legacy
from services.tent_service import TentService
from core.dependencies import get_tent_service
from models.schemas import PhaseTransitionRequest, GrowProfilePatch, IrrigationPlanPayload, ManualIrrigationPayload, StrainPayload, TentPayload, CameraPositionsPayload

router = APIRouter()


def _admin_username(request: Request) -> str:
    token = request.cookies.get("caop_session")
    session = legacy.get_session(token)
    if not session or (session.get("role") or "") != "admin":
        raise HTTPException(status_code=403, detail="admin required")
    return str(session.get("username") or "admin")


@router.get('/tents')
def list_tents(request: Request, service: TentService = Depends(get_tent_service)):
    return service.list_tents(include_sensitive=(legacy.get_session(request.cookies.get('caop_session')) or {}).get('role') == 'admin')


@router.post('/tents', dependencies=[Depends(_admin_username)])
def create_tent(payload: TentPayload, service: TentService = Depends(get_tent_service)):
    return service.create_tent(payload)


@router.put('/tents/{tent_id}', dependencies=[Depends(_admin_username)])
def update_tent(tent_id: int, payload: TentPayload, service: TentService = Depends(get_tent_service)):
    return service.update_tent(tent_id, payload)


@router.delete('/tents/{tent_id}', dependencies=[Depends(_admin_username)])
def delete_tent(tent_id: int, service: TentService = Depends(get_tent_service)):
    return service.delete_tent(tent_id)


@router.get('/tents/{tent_id}/vpd-auto/status')
def get_vpd_auto_status(tent_id: int):
    """Read-only status for the authenticated dashboard (including guests)."""
    from services.vpd_auto_store import get_badge_status
    return get_badge_status(tent_id)


@router.get('/tents/{tent_id}/vpd-auto')
def get_vpd_auto(tent_id: int, request: Request):
    _admin_username(request)
    from services.vpd_auto_store import get_plan
    return get_plan(tent_id)


@router.put('/tents/{tent_id}/vpd-auto', dependencies=[Depends(_admin_username)])
def put_vpd_auto(tent_id: int, payload: dict):
    from services.vpd_auto_store import save_plan
    return save_plan(tent_id, payload)


@router.get('/tents/{tent_id}/phase-transition', dependencies=[Depends(_admin_username)])
def phase_transition_preview(tent_id: int, phase: int = Query(ge=1, le=3), service: TentService = Depends(get_tent_service)):
    from services.phase_schedule import preview, ScheduleError
    try:
        return preview(legacy, tent_id, service, phase)
    except ScheduleError as exc:
        raise HTTPException(409, detail={"code": "light_schedule_unavailable", "message": str(exc)}) from exc


@router.post('/tents/{tent_id}/phase-transition')
def phase_transition(tent_id: int, payload: PhaseTransitionRequest, request: Request,
                         service: TentService = Depends(get_tent_service)):
    from services.phase_schedule import transition, ScheduleError
    username = _admin_username(request)
    try:
        return transition(legacy, tent_id, service, payload, username)
    except (ScheduleError, ValueError) as exc:
        raise HTTPException(409, detail={"code": "flowering_transition_conflict", "message": str(exc)}) from exc


@router.get('/tents/{tent_id}/grow-profile')
def get_grow_profile(tent_id: int, request: Request, service: TentService = Depends(get_tent_service)):
    _admin_username(request)
    return service.get_grow_profile(tent_id)


@router.patch('/tents/{tent_id}/grow-profile', dependencies=[Depends(_admin_username)])
def update_grow_profile(tent_id: int, payload: GrowProfilePatch, request: Request, service: TentService = Depends(get_tent_service)):
    username = _admin_username(request)
    from services.phase_schedule import phase_write_lock
    with phase_write_lock:
        return service.update_grow_profile(tent_id, payload, username)


@router.get('/strains')
def list_strains():
    return legacy.list_strains()


@router.get('/strains.csv')
def download_strains_csv():
    return legacy.download_strains_csv()


@router.post('/strains/import.csv', dependencies=[Depends(_admin_username)])
async def import_strains_csv(request: Request):
    return await legacy.import_strains_csv(request)


@router.post('/strains', dependencies=[Depends(_admin_username)])
def create_strain(payload: StrainPayload, request: Request):
    return legacy.create_strain(payload, request)


@router.put('/strains/{strain_id}', dependencies=[Depends(_admin_username)])
def update_strain(strain_id: int, payload: StrainPayload, request: Request):
    return legacy.update_strain(strain_id, payload, request)


@router.delete('/strains/{strain_id}', dependencies=[Depends(_admin_username)])
def delete_strain(strain_id: int, request: Request):
    return legacy.delete_strain(strain_id, request)


@router.get('/tents/{tent_id}/irrigation-plan')
def get_irrigation_plan(tent_id: int, service: TentService = Depends(get_tent_service)):
    return service.get_irrigation_plan(tent_id)


@router.put('/tents/{tent_id}/irrigation-plan', dependencies=[Depends(_admin_username)])
def update_irrigation_plan(tent_id: int, payload: IrrigationPlanPayload, service: TentService = Depends(get_tent_service)):
    return service.update_irrigation_plan(tent_id, payload)


@router.get('/tents/{tent_id}/heap/export.csv')
def export_heap_24h_csv(tent_id: int, request: Request):
    # Delegated helper performs its own mandatory admin-session check.
    return legacy.export_heap_24h_csv(tent_id, request)


@router.get('/tents/{tent_id}/latest')
def latest_state(tent_id: int, request: Request, service: TentService = Depends(get_tent_service)):
    return service.latest(tent_id, request)


@router.get('/tents/{tent_id}/shelly/light/schedule')
def shelly_light_schedule(tent_id: int, refresh: bool = False):
    """Expose the existing read-only schedule in the production modular API."""
    return legacy.shelly_light_schedule(tent_id, refresh=refresh)


@router.get('/tents/{tent_id}/camera-positions')
def get_camera_positions(tent_id: int):
    return legacy.get_tent_camera_positions(tent_id)


@router.put('/tents/{tent_id}/camera-positions', dependencies=[Depends(_admin_username)])
def update_camera_positions(tent_id: int, payload: CameraPositionsPayload, request: Request):
    _admin_username(request)
    return legacy.put_tent_camera_positions(tent_id, payload, request)


@router.get('/tents/{tent_id}/preview')
def preview(
    tent_id: int,
    w: int = 1280,
    h: int = 720,
    q: int = 85,
    hdr: bool = False,
    service: TentService = Depends(get_tent_service),
):
    return service.preview(tent_id, w=w, h=h, q=q, hdr=hdr)


@router.get('/tents/{tent_id}/shelly/last-switches')
def shelly_last_switches(tent_id: int, max_rows: int = 5000, service: TentService = Depends(get_tent_service)):
    return service.shelly_last_switches(tent_id, max_rows)


@router.get('/tents/{tent_id}/shelly/main/direct')
def shelly_main_direct_state(tent_id: int, service: TentService = Depends(get_tent_service)):
    return service.shelly_main_direct(tent_id)


@router.get('/tents/{tent_id}/shelly/exhaust/direct')
def shelly_exhaust_direct_state(tent_id: int, service: TentService = Depends(get_tent_service)):
    return service.shelly_exhaust_direct(tent_id)


@router.get('/tents/{tent_id}/shelly/direct-all')
def shelly_direct_all_state(tent_id: int, service: TentService = Depends(get_tent_service)):
    return service.shelly_direct_all(tent_id)


@router.post('/tents/{tent_id}/actions/shelly/{device}/toggle', dependencies=[Depends(_admin_username)])
def toggle_shelly(tent_id: int, device: str, service: TentService = Depends(get_tent_service)):
    return service.toggle_shelly(tent_id, device)


@router.post('/tents/{tent_id}/actions/shelly/reset-energy', dependencies=[Depends(_admin_username)])
def reset_shelly_energy(tent_id: int, service: TentService = Depends(get_tent_service)):
    return service.reset_shelly_energy(tent_id)


@router.post('/tents/{tent_id}/actions/relay/{relay_idx}/toggle', dependencies=[Depends(_admin_username)])
def toggle_relay(tent_id: int, relay_idx: int, service: TentService = Depends(get_tent_service)):
    return service.toggle_relay(tent_id, relay_idx)


@router.post('/tents/{tent_id}/actions/startWatering', dependencies=[Depends(_admin_username)])
def start_watering(tent_id: int, payload: ManualIrrigationPayload, service: TentService = Depends(get_tent_service)):
    return service.start_watering(tent_id,payload)


@router.post('/tents/{tent_id}/actions/pump/{pump_idx}/trigger10s', dependencies=[Depends(_admin_username)])
def trigger_pump(tent_id: int, pump_idx: int, service: TentService = Depends(get_tent_service)):
    return service.trigger_pump(tent_id, pump_idx)


@router.post('/tents/{tent_id}/actions/pingTank', dependencies=[Depends(_admin_username)])
def ping_tank(tent_id: int, service: TentService = Depends(get_tent_service)):
    return service.ping_tank(tent_id)
