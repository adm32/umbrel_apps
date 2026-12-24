"""HTTP server: JSON API for the web UI, widget endpoints and static files."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Dict

import aiohttp
from aiohttp import web

from . import config, docker_api, settings, smart, storage
from .util import clean_host, jobs

if config.DEMO:
    from . import demo

    demo.apply()

from . import netlab, network, sandbox, studio as studio_mod, widgets  # noqa: E402
from .devices import devices, norm_mac, wake  # noqa: E402
from .auth import COOKIE, auth, check_password, client_ip, is_internal, is_local, totp_match, totp_secret, totp_uri  # noqa: E402
from .downloader import downloader  # noqa: E402
from .events import events  # noqa: E402
from .notify import NotifyError, notifier, send as notify_send  # noqa: E402
from .cleaner import Cleaner  # noqa: E402
from .network import SpeedTest  # noqa: E402
from .processes import ProcessMonitor  # noqa: E402
from .sampler import Sampler  # noqa: E402

log = logging.getLogger("vitals")
VERSION = os.environ.get("APP_VERSION", "1.4.0")


class State:
    sampler: Sampler
    procs: ProcessMonitor
    speed: SpeedTest
    cleaner: Cleaner
    studio: studio_mod.Studio
    session: aiohttp.ClientSession
    flush: Any = None
    last_lan_scan: float = 0.0
    last_yt_check: float = 0.0


S = State()
TASKS = web.AppKey("tasks", list)


def ok(data: Any, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, dumps=_dumps)


def _dumps(o: Any) -> str:
    import json
    return json.dumps(o, default=lambda x: sorted(x) if isinstance(x, set) else str(x), separators=(",", ":"))


def err(msg: str, status: int = 400) -> web.Response:
    return ok({"error": msg}, status)


async def body(request: web.Request) -> Dict[str, Any]:
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def start_job(kind: str, fn, single: bool = True) -> web.Response:
    if single:
        running = jobs.running(kind)
        if running:
            return ok(running.to_dict())
    job = jobs.start(kind, fn)
    return ok(job.to_dict())


# ---------------------------------------------------------------- background loops

async def sampler_loop(app: web.Application) -> None:
    last_save = time.monotonic()
    await asyncio.sleep(config.SAMPLE_INTERVAL)
    while True:
        t0 = time.monotonic()
        try:
            await S.sampler.sample()
        except Exception:
            log.exception("sample failed")
        try:
            notifier.process(S.sampler.snapshot.get("alerts", []))
            if notifier.queue and (S.flush is None or S.flush.done()):
                S.flush = asyncio.ensure_future(notifier.flush(S.session))  # never block sampling on a slow webhook
        except Exception:
            log.exception("notifications failed")
        if S.procs.active:
            try:
                await S.procs.sample(S.sampler.snapshot.get("memory", {}).get("total", 0))
            except Exception:
                log.exception("process sample failed")
        if time.monotonic() - last_save > 300:
            S.sampler.save()
            last_save = time.monotonic()
        await asyncio.sleep(max(0.2, config.SAMPLE_INTERVAL - (time.monotonic() - t0)))


async def slow_loop(app: web.Application) -> None:
    """SMART every 30 min, latency every 5 s, scheduled speed tests."""
    last_smart = float("-inf")
    await asyncio.sleep(1)
    while True:
        try:
            await S.sampler.latency.tick()
        except Exception:
            log.exception("latency tick failed")
        if time.monotonic() - last_smart > 1800:
            last_smart = time.monotonic()
            asyncio.ensure_future(S.sampler.refresh_smart())
        marker = config.DATA / "ytdl" / ".updated"
        stale = not marker.exists() or time.time() - marker.stat().st_mtime > 7 * 86400
        if stale and not jobs.running("ytupdate") and not downloader.updating and time.time() - S.last_yt_check > 6 * 3600:
            S.last_yt_check = time.time()  # YouTube changes often: keep yt-dlp fresh, at most weekly

            async def bg_update(job):
                v = await downloader.update(automatic=True)
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.touch()
                return {"version": v}
            jobs.start("ytupdate", bg_update)
        mins = settings.get()["lan_scan_minutes"]
        if mins and not jobs.running("lanscan") and time.time() - S.last_lan_scan > mins * 60:
            S.last_lan_scan = time.time()
            jobs.start("lanscan", lambda job: netlab.lan_scan(job, None))
        hours = settings.get()["auto_speedtest_hours"]
        last = S.speed.latest()
        if hours and not jobs.running("speedtest") and (not last or time.time() - last["at"] > hours * 3600):
            if time.time() - S.speed.last_auto > 600:
                S.speed.last_auto = time.time()
                jobs.start("speedtest", lambda job: S.speed.run(job, S.session))
        await asyncio.sleep(network.LatencyMonitor.INTERVAL)


def _tidy_downloader() -> None:
    import shutil
    shutil.rmtree(config.DATA / "pylib", ignore_errors=True)  # up to 1.3.0 the updated yt-dlp was here
    for d in (config.DATA / "ytdl").glob("work-*"):  # left over from a job that a restart cut off
        shutil.rmtree(d, ignore_errors=True)
    log.info("downloader sandbox: %s", sandbox.level())


async def on_startup(app: web.Application) -> None:
    settings.load()
    await asyncio.get_running_loop().run_in_executor(None, _tidy_downloader)
    S.session = aiohttp.ClientSession(headers={"User-Agent": f"Vitals/{VERSION} (umbrelOS app)"})
    S.sampler = Sampler()
    S.sampler.session = S.session
    S.procs = ProcessMonitor()
    S.speed = SpeedTest()
    S.cleaner = Cleaner()
    S.studio = studio_mod.Studio()
    S.flush = None
    S.last_lan_scan = time.time() - 60 * 60 * 24 + 120  # first background scan ~2 min after start
    S.last_yt_check = time.time() - 6 * 3600 + 300      # first yt-dlp freshness check ~5 min after start
    events.listeners.append(notifier.on_event)
    await S.sampler.sample()
    app[TASKS] = [asyncio.ensure_future(sampler_loop(app)), asyncio.ensure_future(slow_loop(app))]


async def on_cleanup(app: web.Application) -> None:
    for t in app.get(TASKS, []):
        t.cancel()
    try:
        S.sampler.save()
    except Exception:
        log.exception("save failed")
    await S.session.close()
    await docker_api.close()


# ---------------------------------------------------------------- routes

routes = web.RouteTableDef()


@routes.get("/api/live")
async def live(request: web.Request) -> web.Response:
    return ok(S.sampler.snapshot)


@routes.get("/api/history")
async def history(request: web.Request) -> web.Response:
    return ok({"range": request.query.get("range", "5m"), "points": S.sampler.history(request.query.get("range", "5m"))})


@routes.get("/api/system")
async def system(request: web.Request) -> web.Response:
    return ok({**S.sampler.static, "version": VERSION, "demo": config.DEMO,
               "dockerAvailable": docker_api.available() or config.DEMO,
               "smartAvailable": smart.available() or config.DEMO,
               "powerAvailable": bool(S.sampler.rapl.zones) or S.sampler.plug.watts is not None,
               "powerError": S.sampler.rapl.error})


@routes.get("/api/settings")
async def get_settings(request: web.Request) -> web.Response:
    return ok(settings.get())


@routes.put("/api/settings")
async def put_settings(request: web.Request) -> web.Response:
    return ok(settings.update(await body(request)))


# storage --------------------------------------------------------------------

@routes.get("/api/storage")
async def get_storage(request: web.Request) -> web.Response:
    drives = await S.sampler.update_drives(force=request.query.get("refresh") == "1")
    out = []
    for d in drives:
        sm = smart.cached(d["name"]) or await smart.read(d["name"], d["transport"])
        out.append({**d, "io": S.sampler.snapshot.get("disks", {}).get(d["name"]),
                    "ioHistory": list(S.sampler.disk_short.get(d["name"], [])),
                    "smart": {k: v for k, v in sm.items() if k != "attributes"}})
    bench = jobs.latest("benchmark")
    analysis = jobs.latest("analyze")
    return ok({"drives": out, "umbrel": S.sampler.snapshot.get("storage"),
               "targets": storage.writable_targets(),
               "lastBenchmark": bench.result if bench and bench.status == "done" else None,
               "analysis": analysis.result if analysis and analysis.status == "done" else None})


@routes.get("/api/storage/{dev}/smart")
async def get_smart(request: web.Request) -> web.Response:
    dev = request.match_info["dev"]
    d = next((x for x in S.sampler.refresh_drives() if x["name"] == dev), None)
    if not d:
        return err("Unknown drive", 404)
    return ok(await smart.read(dev, d["transport"], force=request.query.get("refresh") == "1"))


@routes.post("/api/storage/{dev}/selftest")
async def selftest(request: web.Request) -> web.Response:
    dev = request.match_info["dev"]
    if dev not in S.sampler.drive_names and not config.DEMO:
        return err("Unknown drive", 404)
    return ok({"message": await smart.self_test(dev)})


@routes.post("/api/storage/benchmark")
async def benchmark(request: web.Request) -> web.Response:
    b = await body(request)
    mount = str(b.get("mountpoint", ""))
    size = int(b.get("sizeMb", 512))
    if size not in (256, 512, 1024, 2048):
        size = 512
    return start_job("benchmark", lambda job: storage.benchmark(job, mount, size))


@routes.post("/api/storage/analyze")
async def analyze(request: web.Request) -> web.Response:
    return start_job("analyze", storage.analyze_apps)


# network --------------------------------------------------------------------

@routes.get("/api/network")
async def get_network(request: web.Request) -> web.Response:
    ifaces, public = await asyncio.gather(network.interfaces(), network.public_info(S.session))
    _, gw = network.default_route()
    return ok({
        "interfaces": ifaces, "gateway": gw, "dns": network.dns_servers(), "public": public,
        "usage": S.sampler.usage.summary(), "latency": S.sampler.latency.summary(),
        "speedtest": {"last": S.speed.latest(), "history": S.speed.history[-30:]},
        "subnet": network.local_subnet(),
    })


@routes.post("/api/speedtest")
async def speedtest(request: web.Request) -> web.Response:
    return start_job("speedtest", lambda job: S.speed.run(job, S.session))


@routes.get("/api/speedtest/history")
async def speedtest_history(request: web.Request) -> web.Response:
    return ok(S.speed.history)


# activity -------------------------------------------------------------------

@routes.get("/api/processes")
async def get_processes(request: web.Request) -> web.Response:
    first = not S.procs.active and not S.procs.rows
    S.procs.touch()
    if first:
        await S.procs.sample(S.sampler.snapshot.get("memory", {}).get("total", 0))
        await asyncio.sleep(1.0)
        await S.procs.sample(S.sampler.snapshot.get("memory", {}).get("total", 0))
    return ok(S.procs.snapshot())


# network lab ----------------------------------------------------------------

@routes.post("/api/tools/{tool}")
async def tool(request: web.Request) -> web.Response:
    name = request.match_info["tool"]
    b = await body(request)
    try:
        if name in ("ping", "traceroute", "portscan"):
            clean_host(str(b.get("host", "")))  # reject bad input before starting anything
        if name == "ping":
            host = str(b.get("host", ""))
            return start_job("ping", lambda job: netlab.ping(job, host, int(b.get("count", 10))), single=False)
        if name == "traceroute":
            host = str(b.get("host", ""))
            return start_job("traceroute", lambda job: netlab.traceroute(job, host, str(b.get("mode", "udp"))), single=False)
        if name == "portscan":
            host = str(b.get("host", ""))
            netlab.parse_ports(str(b.get("ports", "common")))  # validate early
            return start_job("portscan", lambda job: netlab.port_scan(job, host, str(b.get("ports", "common"))), single=False)
        if name == "lanscan":
            return start_job("lanscan", lambda job: netlab.lan_scan(job, b.get("subnet") or None))
        if name == "dns":
            return ok(await netlab.dns_lookup(str(b.get("name", "")), str(b.get("type", "A")), str(b.get("server", "system"))))
    except ValueError as e:
        return err(str(e))
    return err("Unknown tool", 404)


@routes.get("/api/tools/listening")
async def get_listening(request: web.Request) -> web.Response:
    try:
        return ok(await netlab.listening())
    except Exception as e:
        return err(str(e), 500)


@routes.get("/api/tools/lanscan/last")
async def lan_last(request: web.Request) -> web.Response:
    j = jobs.latest("lanscan")
    return ok(j.result if j and j.status == "done" else None)


# LAN transfer test (browser <-> this Umbrel) -------------------------------

_ZEROS = b"\x00" * (1 << 20)


@routes.get("/api/lantest/download")
async def lan_download(request: web.Request) -> web.StreamResponse:
    mb = max(1, min(int(request.query.get("mb", "100")), 2000))
    resp = web.StreamResponse(headers={"Content-Type": "application/octet-stream", "Cache-Control": "no-store",
                                       "Content-Length": str(mb << 20)})
    await resp.prepare(request)
    chunk = os.urandom(1 << 20)  # incompressible, so proxies can't cheat
    try:
        for _ in range(mb):
            await resp.write(chunk)
        await resp.write_eof()
    except (ConnectionError, asyncio.CancelledError):
        pass  # the browser stops reading once it has measured enough
    return resp


@routes.post("/api/lantest/upload")
async def lan_upload(request: web.Request) -> web.Response:
    n = 0
    t0 = time.perf_counter()
    async for chunk in request.content.iter_any():
        n += len(chunk)
    return ok({"bytes": n, "seconds": time.perf_counter() - t0})


# jobs -----------------------------------------------------------------------

@routes.get("/api/jobs/{id}")
async def get_job(request: web.Request) -> web.Response:
    j = jobs.get(request.match_info["id"])
    if not j:
        return err("Job not found", 404)
    return ok(j.to_dict(int(request.query.get("since", "0"))))


@routes.post("/api/jobs/{id}/cancel")
async def cancel_job(request: web.Request) -> web.Response:
    return ok({"cancelled": jobs.cancel(request.match_info["id"])})


# cleaner --------------------------------------------------------------------

@routes.post("/api/cleaner/scan")
async def cleaner_scan(request: web.Request) -> web.Response:
    return start_job("cleanscan", S.cleaner.scan)


@routes.get("/api/cleaner")
async def cleaner_state(request: web.Request) -> web.Response:
    return ok({"scan": S.cleaner.scan_result, "stats": S.cleaner.stats})


@routes.post("/api/cleaner/clean")
async def cleaner_clean(request: web.Request) -> web.Response:
    b = await body(request)
    sel = b.get("selection") or {}
    if not isinstance(sel, dict):
        return err("Bad selection")
    sel = {str(k): [str(i) for i in v] for k, v in sel.items() if isinstance(v, list)}
    scan_id = str(b.get("scanId", ""))
    return start_job("clean", lambda job: S.cleaner.clean(job, scan_id, sel))


# studio ---------------------------------------------------------------------

@routes.get("/api/studio/browse")
async def studio_browse(request: web.Request) -> web.Response:
    try:
        return ok(studio_mod.browse(request.query.get("path") or None))
    except ValueError as e:
        return err(str(e))


@routes.post("/api/studio/scan")
async def studio_scan(request: web.Request) -> web.Response:
    b = await body(request)
    path = str(b.get("path", ""))
    return start_job("studioscan", lambda job: S.studio.scan(job, path))


@routes.get("/api/studio")
async def studio_state(request: web.Request) -> web.Response:
    return ok({"last": S.studio.last, "drives": storage.writable_targets()})


@routes.post("/api/studio/delete")
async def studio_delete(request: web.Request) -> web.Response:
    b = await body(request)
    ids = [str(i) for i in (b.get("ids") or [])][:5000]
    try:
        return ok(S.studio.delete(ids))
    except ValueError as e:
        return err(str(e))


# sign-in (only required when Vitals is reached through a public domain) -----

ALWAYS_LOGIN = os.environ.get("VITALS_ALWAYS_LOGIN") == "1"  # also ask at home (off by default)


class ProxyGate:
    """At home Vitals opens without its own password, because Umbrel's login is in front of it. That is only
    true for what comes through Umbrel's proxy: the other apps share a network with Vitals and could
    call it directly, so a hacked app would get the whole server. This knows the proxy's address."""

    def __init__(self) -> None:
        self.ips: set = set()
        self.at = float("-inf")

    async def refresh(self, peer: str) -> None:
        age = time.monotonic() - self.at
        if age < 2 or (age < 60 and peer in self.ips):
            return
        self.at = time.monotonic()
        try:
            found = await docker_api.proxy_ips(config.APP_ID)
        except Exception:  # Docker is busy or missing: keep what we know
            return
        if found:
            self.ips = found

    def allows(self, peer: str) -> bool:
        return not self.ips or peer in self.ips  # no proxy found (a development computer): as before


gate = ProxyGate()


def _local(request: web.Request) -> bool:
    return not ALWAYS_LOGIN and gate.allows(request.remote or "") and is_local(request.headers, request.remote, request.host)


def _https(request: web.Request) -> bool:
    return request.secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https" \
        or '"https"' in request.headers.get("Cf-Visitor", "")


def _signed_in(request: web.Request) -> bool:
    return auth.check_session(request.cookies.get(COOKIE)) is not None


def _start_session(request: web.Request, resp: web.Response, remember: bool) -> web.Response:
    ip = client_ip(request.headers, request.remote)
    token = auth.create_session(ip, request.headers.get("User-Agent", ""), remember)
    resp.set_cookie(COOKIE, token, httponly=True, samesite="Lax", secure=_https(request), path="/",
                    max_age=30 * 86400 if remember else None)
    return resp


@routes.get("/login")
async def login_page(request: web.Request) -> web.StreamResponse:
    if _local(request) or _signed_in(request):
        raise web.HTTPFound("/")
    return web.FileResponse(config.WEB_DIR / "login.html", headers={"Cache-Control": "no-store"})


@routes.get("/api/auth/status")
async def auth_status(request: web.Request) -> web.Response:
    local = _local(request)
    return ok({"configured": auth.configured, "totp": auth.totp_on, "local": local,
               "signedIn": _signed_in(request), "required": not local})


async def _brake(ip: str) -> None:
    import asyncio as _a
    delay = auth.global_delay()
    if delay:
        await _a.sleep(delay)


@routes.post("/api/auth/login")
async def auth_login(request: web.Request) -> web.Response:
    b = await body(request)
    ip = client_ip(request.headers, request.remote)
    wait = auth.locked_for(ip)
    if wait:
        return err(f"Too many wrong attempts. Try again in {int(wait // 60) + 1} min.", 429)
    await _brake(ip)
    if not auth.configured:
        return err("Remote access isn't set up yet. Set a password in Vitals → Settings → Security from your home network.", 403)
    loop = asyncio.get_running_loop()
    good, why = await loop.run_in_executor(None, auth.verify, str(b.get("password", "")), str(b.get("code", "")))
    if not good:
        if why == "totp" and not str(b.get("code", "")).strip():
            return ok({"needCode": True}, 401)  # right password, now ask for the 6-digit code
        lock = auth.record_failure(ip)
        msg = "Wrong code" if why == "totp" else "Wrong password"
        return err(f"{msg}. Locked for {int(lock // 60)} min." if lock else msg, 429 if lock else 401)
    auth.record_success(ip)
    return _start_session(request, ok({"ok": True}), bool(b.get("remember")))


@routes.post("/api/auth/setup")
async def auth_setup(request: web.Request) -> web.Response:
    """Create the password. From outside the home network this needs the one-time setup code."""
    b = await body(request)
    ip = client_ip(request.headers, request.remote)
    if auth.configured and not (_local(request) or _signed_in(request)):
        return err("A password is already set", 403)
    if not auth.configured and not _local(request):
        if auth.locked_for(ip):
            return err("Too many wrong attempts. Try again later.", 429)
        import hmac as _hm
        given = str(b.get("setupCode", "")).strip().upper()
        if not auth.setup_code() or not _hm.compare_digest(given, auth.setup_code()):
            auth.record_failure(ip)
            return err("That setup code isn't right. It's in Files → Apps → adam-vitals → data → SETUP-CODE.txt", 403)
    if auth.configured:
        return err("Use Change password in Settings", 400)
    try:
        auth.set_password(str(b.get("password", "")))
    except ValueError as e:
        return err(str(e))
    resp = ok({"ok": True})
    return resp if _local(request) else _start_session(request, resp, True)


@routes.post("/api/auth/logout")
async def auth_logout(request: web.Request) -> web.Response:
    auth.end_session(request.cookies.get(COOKIE))
    resp = ok({"ok": True})
    resp.del_cookie(COOKIE, path="/")
    return resp


@routes.get("/api/auth/security")
async def auth_security(request: web.Request) -> web.Response:
    return ok({"configured": auth.configured, "totp": auth.totp_on, "local": _local(request),
               "sessions": auth.list_sessions(request.cookies.get(COOKIE))})


@routes.post("/api/auth/password")
async def auth_password(request: web.Request) -> web.Response:
    b = await body(request)
    if auth.configured:
        loop = asyncio.get_running_loop()
        good = await loop.run_in_executor(None, check_password, str(b.get("current", "")), auth.password)
        if not good:
            return err("Your current password isn't right")
    try:
        auth.set_password(str(b.get("password", "")))
    except ValueError as e:
        return err(str(e))
    ended = auth.end_all(keep=request.cookies.get(COOKIE))
    return ok({"ok": True, "signedOut": ended})


@routes.post("/api/auth/sessions/end")
async def auth_end_session(request: web.Request) -> web.Response:
    b = await body(request)
    if b.get("all"):
        return ok({"ended": auth.end_all(keep=request.cookies.get(COOKIE))})
    return ok({"ended": int(auth.end_session_id(str(b.get("id", ""))))})


@routes.get("/api/auth/totp/setup")
async def totp_setup(request: web.Request) -> web.Response:
    import segno
    auth.pending_totp = totp_secret()
    uri = totp_uri(auth.pending_totp, f"Vitals ({request.host.split(':')[0]})")
    svg = segno.make(uri, error="m").svg_inline(scale=5, dark="#1c1815", light="#ffffff", border=2)
    return ok({"secret": auth.pending_totp, "uri": uri, "svg": svg})


@routes.post("/api/auth/totp/enable")
async def totp_enable(request: web.Request) -> web.Response:
    b = await body(request)
    if not auth.pending_totp or totp_match(auth.pending_totp, str(b.get("code", ""))) is None:
        return err("That code didn't match — check the time on your phone and try the newest code")
    auth.totp = {"enabled": True, "secret": auth.pending_totp, "lastStep": -1}
    auth.pending_totp = None
    auth.save()
    return ok({"ok": True})


@routes.post("/api/auth/totp/disable")
async def totp_disable(request: web.Request) -> web.Response:
    b = await body(request)
    if not auth.configured or not check_password(str(b.get("password", "")), auth.password):
        return err("Enter your password to turn off two-factor codes")
    auth.totp = {}
    auth.save()
    return ok({"ok": True})


# timeline, notifications, devices, export -----------------------------------

@routes.get("/api/events")
async def get_events(request: web.Request) -> web.Response:
    limit = max(1, min(int(request.query.get("limit", "50")), 1000))
    return ok({"events": events.recent(limit, request.query.get("kind") or None),
               "uptime": S.sampler.latency.uptime()})


@routes.post("/api/notify/test")
async def notify_test(request: web.Request) -> web.Response:
    b = await body(request)
    cfg = {**settings.get()["notify"], **(b.get("notify") or {})}
    try:
        await notify_send(S.session, "Vitals test", "Notifications from your Umbrel are working.", "good", cfg)
    except NotifyError as e:
        return err(str(e))
    return ok({"sent": True})


@routes.get("/api/devices")
async def get_devices(request: web.Request) -> web.Response:
    j = jobs.latest("lanscan")
    last = j.result if j and j.status == "done" else None
    if last:
        devices.annotate(last["devices"])
    return ok({"last": last, "known": devices.known, "subnet": network.local_subnet()})


@routes.put("/api/devices/{mac}")
async def rename_device(request: web.Request) -> web.Response:
    b = await body(request)
    try:
        return ok(devices.rename(request.match_info["mac"], str(b.get("nickname", ""))))
    except ValueError as e:
        return err(str(e))


@routes.post("/api/tools/wol")
async def wol(request: web.Request) -> web.Response:
    b = await body(request)
    try:
        mac = norm_mac(str(b.get("mac", "")))
        return ok({"message": await wake(mac, network.local_subnet())})
    except ValueError as e:
        return err(str(e))
    except RuntimeError as e:
        return err(str(e), 500)


def _csv(name: str, header: list, rows: list) -> web.Response:
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return web.Response(text=buf.getvalue(), content_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))


@routes.get("/api/export/{what}")
async def export(request: web.Request) -> web.Response:
    what = request.match_info["what"]
    if what == "history.csv":
        pts = S.sampler.history(request.query.get("range", "24h"))
        return _csv("vitals-history.csv",
                    ["time", "cpu_percent", "memory_percent", "cpu_temp_c", "power_w", "net_down_bytes_s",
                     "net_up_bytes_s", "disk_read_bytes_s", "disk_write_bytes_s"],
                    [[_iso(p["t"]), p.get("cpu"), p.get("mem"), p.get("temp"), p.get("power"), p.get("rx"),
                      p.get("tx"), p.get("dr"), p.get("dw")] for p in pts])
    if what == "speedtests.csv":
        return _csv("vitals-speedtests.csv",
                    ["time", "download_mbps", "upload_mbps", "ping_ms", "jitter_ms", "bufferbloat", "isp", "server"],
                    [[_iso(r["at"]), r.get("download"), r.get("upload"), r.get("ping"), r.get("jitter"),
                      r.get("bufferbloat"), r.get("isp"), r.get("colo")] for r in S.speed.history])
    if what == "events.csv":
        return _csv("vitals-events.csv", ["time", "kind", "level", "text"],
                    [[_iso(e["at"]), e["kind"], e["level"], e["text"]] for e in reversed(events.recent(1000))])
    return err("Unknown export", 404)


# downloader (YouTube & co. -> MP3 / WAV / MP4) -------------------------------

@routes.get("/api/yt")
async def yt_state(request: web.Request) -> web.Response:
    running = [j.to_dict() for j in jobs._jobs.values() if j.kind == "ytdl" and j.status == "running"]
    return ok({"items": downloader.items(), "folder": downloader_display(), "version": await downloader.version(),
               "updating": downloader.updating, "running": running, "sandbox": sandbox.level()})


def downloader_display() -> str:
    from .downloader import display_dir
    return display_dir()


@routes.post("/api/yt/info")
async def yt_info(request: web.Request) -> web.Response:
    b = await body(request)
    try:
        return ok(await downloader.info(str(b.get("url", ""))))
    except ValueError as e:
        return err(str(e))
    except RuntimeError as e:
        return err(str(e), 422)


@routes.post("/api/yt/download")
async def yt_download(request: web.Request) -> web.Response:
    b = await body(request)
    from .downloader import check_url
    url, fmt, quality = str(b.get("url", "")), str(b.get("format", "mp3")), str(b.get("quality", "1080"))
    try:
        check_url(url)
        if fmt not in ("mp3", "wav", "mp4"):
            raise ValueError("Pick MP3, WAV or MP4")
    except ValueError as e:
        return err(str(e))
    return start_job("ytdl", lambda job: downloader.download(job, url, fmt, quality), single=False)


@routes.get("/api/yt/file/{id}")
async def yt_file(request: web.Request) -> web.StreamResponse:
    from urllib.parse import quote
    p = downloader.safe_path(request.match_info["id"])
    if not p:
        return err("That file is gone", 404)
    name = os.path.basename(p)
    return web.FileResponse(p, headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}",
                                        "Cache-Control": "no-store"})


@routes.post("/api/yt/delete")
async def yt_delete(request: web.Request) -> web.Response:
    b = await body(request)
    return ok({"deleted": downloader.delete(str(b.get("id", "")))})


@routes.post("/api/yt/update")
async def yt_update(request: web.Request) -> web.Response:
    async def run_update(job):
        job.phase = "Downloading the newest yt-dlp"
        v = await downloader.update()
        (config.DATA / "ytdl" / ".updated").touch()
        return {"version": v}
    return start_job("ytupdate", run_update)


# widgets (fetched by umbreld, not through the app proxy) ---------------------

@routes.get("/widgets/{id}")
async def widget(request: web.Request) -> web.Response:
    wid = request.match_info["id"]
    if wid == "apps":
        S.procs.touch()
        if not S.procs.rows:
            await S.procs.sample(S.sampler.snapshot.get("memory", {}).get("total", 0))
    ctx = {
        "today": S.sampler.usage.summary()["today"],
        "drives": S.sampler.drive_names,
        "driveList": S.sampler.drives,
        "speedtest": S.speed.latest(),
        "apps": S.procs.apps,
    }
    data = widgets.build(wid, S.sampler.snapshot, ctx)
    if data is None:
        return err("Unknown widget", 404)
    return ok(data)


# static ---------------------------------------------------------------------

@routes.get("/")
async def index(request: web.Request) -> web.FileResponse:
    return web.FileResponse(config.WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})


PUBLIC_PATHS = {"/login", "/js/login.js", "/api/auth/status", "/api/auth/login", "/api/auth/setup", "/api/auth/logout"}
PUBLIC_PREFIXES = ("/css/", "/fonts/", "/img/")
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                               "img-src 'self' data: blob: https: http:; connect-src 'self'; font-src 'self'; "
                               "object-src 'none'; base-uri 'none'; form-action 'self'",
}


@web.middleware
async def auth_mw(request: web.Request, handler):
    """Sign-in is only required when Vitals is reached through a public domain / tunnel."""
    path = request.path
    await gate.refresh(request.remote or "")
    allowed = (_local(request) or path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES) or _signed_in(request)
               or (path.startswith("/widgets/") and is_internal(request.headers, request.remote)))
    if not allowed:
        if path.startswith(("/api/", "/widgets/")):
            resp: web.StreamResponse = err("Sign in required", 401)
        else:
            resp = web.HTTPFound("/login")
            _secure(request, resp)
            raise resp
    else:
        resp = await handler(request)
    _secure(request, resp)
    return resp


def _secure(request: web.Request, resp: web.StreamResponse) -> None:
    if resp.prepared:
        return
    for k, v in SECURITY_HEADERS.items():
        resp.headers.setdefault(k, v)
    if _https(request):
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    if not _local(request):
        resp.headers.setdefault("X-Frame-Options", "DENY")  # no clickjacking from the public domain


@web.middleware
async def errors_mw(request: web.Request, handler):
    if request.method in ("POST", "PUT", "DELETE") and request.path.startswith("/api/"):
        # Cross-site forms and "simple" requests can't send application/json without a
        # CORS preflight (which we never answer), so this blocks CSRF from other sites/apps.
        # (No Origin/Host comparison: Umbrel's proxy may rewrite Host.)
        if request.path != "/api/lantest/upload" and request.content_type != "application/json":
            return err("Expected a JSON request", 415)
    try:
        resp = await handler(request)
    except web.HTTPException:
        raise
    except ValueError as e:
        return err(str(e))
    except Exception as e:  # keep the UI informed instead of a bare 500
        log.exception("request failed: %s", request.path)
        return err(f"{e.__class__.__name__}: {e}", 500)
    if request.path.startswith(("/js/", "/css/", "/img/", "/fonts/")):
        resp.headers.setdefault("Cache-Control", "no-cache")
    return resp


def make_app() -> web.Application:
    app = web.Application(middlewares=[auth_mw, errors_mw], client_max_size=4 * 1024 ** 3)
    app.add_routes(routes)
    for sub in ("js", "css", "img", "fonts"):
        p = config.WEB_DIR / sub
        if p.is_dir():
            app.router.add_static(f"/{sub}/", p)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    web.run_app(make_app(), host="0.0.0.0", port=config.PORT, access_log=None, print=None)


if __name__ == "__main__":
    main()
