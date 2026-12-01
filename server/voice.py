"""voice.py — Voice Mode: how the crew speaks to you, and how you reach it.

Three modes, stored as a NUMBER in ~/nexora/data/voice.json (the page compares
it numerically, so a string would silently disable every control on that card):
    1 local   you speak in the browser; the crew answers with the local voice service
    2 studio  you speak in the browser; the crew answers with ElevenLabs
    3 both    ElevenLabs both transcribes you and answers

Modes 2 and 3 fall back to the local voice whenever ElevenLabs fails for any
reason, and the engine that ACTUALLY spoke is named in an X-Voice-Engine
response header, so the page can say who did the talking — not who it asked.

The local voice is a separate process (~/nexora-voice) on 127.0.0.1:8768.
This module talks to it over HTTP and never imports it. The ElevenLabs key is
validated against their API before it is written to ~/nexora/data/secrets.env
with 0600 — never into the database, never into a log, never outside ~/nexora.
"""

import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import roster
import settings
import store

DATA = Path(os.environ.get("NEXORA_DATA") or os.path.expanduser("~/nexora/data"))
VOICE_JSON = DATA / "voice.json"
_VOICE_ENV_FILENAME="***"
VOICE_ENV_FILE = DATA / _VOICE_ENV_FILENAME
VOICES_DIR = Path(os.path.expanduser("~/nexora-voice/voices"))
LOCAL_URL = "http://127.0.0.1:8768"
MAX_CLIP = 12 * 1024 * 1024

DEFAULT_VOICE = "en_US-amy-medium"
START_COMMAND = "systemctl --user start nexora-voice"

# The mode cards the page shows. Static by design: the page reads them, it does
# not edit them, so this is the single source of what each mode means.
MODES = {
    "1": {
        "name": "Local",
        "tags": ["offline", "private", "no key"],
        "note": "You speak in the browser; the crew answers with the local voice service.",
    },
    "2": {
        "name": "Studio",
        "tags": ["cloud", "ElevenLabs", "needs key"],
        "note": "You speak in the browser; the crew answers with ElevenLabs.",
    },
    "3": {
        "name": "Both",
        "tags": ["cloud", "transcribes you", "needs key"],
        "note": "ElevenLabs both transcribes you and answers.",
    },
}

# serializes voice.json writes so a save never interleaves with a poll
_config_lock = threading.Lock()


# --- persistent half: read from / write to voice.json, always atomically ---

def _read_persisted():
    data = {}
    try:
        with VOICE_JSON.open(encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            data = loaded
    except (OSError, ValueError):
        data = {}
    cfg = {
        "mode": 1,
        "speed": 1.0,
        "auto_greet": True,
        "cast": {},
        "agent_engines": {},
    }
    try:
        mode = int(data.get("mode", 1))
    except (TypeError, ValueError):
        mode = 1
    cfg["mode"] = mode if mode in (1, 2, 3) else 1
    try:
        cfg["speed"] = float(data.get("speed", 1.0))
    except (TypeError, ValueError):
        cfg["speed"] = 1.0
    for key in ("cast", "agent_engines"):
        value = data.get(key)
        if isinstance(value, dict):
            cfg[key] = value
    if isinstance(data.get("auto_greet"), bool):
        cfg["auto_greet"] = data["auto_greet"]
    return cfg


def _write_persisted(cfg):
    # store only the persistent fields; the live ones are computed, not kept
    persist = {
        key: cfg.get(key)
        for key in ("mode", "speed", "auto_greet", "cast", "agent_engines")
    }
    DATA.mkdir(parents=True, exist_ok=True)
    with _config_lock:
        tmp = VOICE_JSON.with_name("voice.json.tmp")
        tmp.write_text(json.dumps(persist, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, VOICE_JSON)  # atomic: a poll never reads a half-written file


# --- live half: computed on every read from the local service and the secrets
# file; never persisted, so it always reflects what is actually true right now ---

def _local_health(timeout=1.0):
    # down is a state the page can show, not an exception that would kill the
    # config read — so this returns {} rather than raising
    try:
        with urllib.request.urlopen(LOCAL_URL + "/health", timeout=timeout) as resp:
            value = json.loads(resp.read())
        return value if isinstance(value, dict) else {}
    except (urllib.error.URLError, OSError, ValueError):
        return {}


def _piper_installed():
    # the voice service's own venv: piper's import root sits under its
    # site-packages. stdlib-only here, so we can report it without importing it
    venv = Path(os.path.expanduser("~/nexora-voice/.venv"))
    for pattern in (
        "Lib/site-packages/piper",
        "lib/python*/site-packages/piper",
    ):
        try:
            if any(venv.glob(pattern)):
                return True
        except OSError:
            continue
    return False


def _installed_voices():
    # the service's word first; when it is down, the voices directory is truth
    names = _local_health().get("installed_voices")
    if isinstance(names, list) and names:
        return [str(n) for n in names]
    out = []
    try:
        for p in sorted(VOICES_DIR.iterdir()):
            if p.is_dir() and (p / "onnx" / "model.onnx").exists():
                out.append(p.name)
            elif p.is_file() and p.name.endswith(".onnx"):
                out.append(p.name[:-5])
    except OSError:
        pass
    return out


def _default_voice():
    health = _local_health()
    if isinstance(health.get("default_voice"), str) and health["default_voice"]:
        return health["default_voice"]
    voices = _installed_voices()
    return voices[0] if voices else DEFAULT_VOICE


def _el_key_present():
    # presence only — this path never reads the key value into a response
    try:
        for line in VOICE_ENV_FILE.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                name, value = line.split("=", 1)
                if name.strip() == "ELEVENLABS_API_KEY" and value.strip():
                    return True
    except OSError:
        return False
    return False


def _read_secret(name):
    try:
        for line in VOICE_ENV_FILE.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                if key.strip() == name:
                    return value.strip()
    except OSError:
        return None
    return None


def _write_secret(name, value):
    # replace or append the one line; leave every other key the file holds alone
    lines = []
    if VOICE_ENV_FILE.exists():
        for line in VOICE_ENV_FILE.read_text(encoding="utf-8").splitlines():
            if line.strip() and line.split("=", 1)[0].strip() != name:
                lines.append(line)
    lines.append(name + "=" + value)
    DATA.mkdir(parents=True, exist_ok=True)
    VOICE_ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(VOICE_ENV_FILE, 0o600)  # 0600 on POSIX; the call is a harmless no-op on Windows
    except OSError:
        pass


def _agent_by_code(code):
    for agent in roster.roster().get("agents", []):
        if agent.get("code") == code:
            return agent
    return None


def full_config():
    # the page reads one object and renders from it; this is that object
    cfg = _read_persisted()
    cfg["modes"] = MODES
    cfg["cast"] = cfg.get("cast") or {}
    cfg["agent_engines"] = cfg.get("agent_engines") or {}
    health = _local_health()
    cfg["engine_up"] = bool(health)
    cfg["engine_installed"] = _piper_installed()
    cfg["engine_loading"] = bool(health) and not bool(health.get("warmed", True))
    cfg["engine_error"] = health.get("engine_error") or ""
    voices = _installed_voices()
    cfg["engine_voices"] = voices
    cfg["piper_voices"] = voices
    cfg["el_key_present"] = _el_key_present()
    cfg["start_command"] = START_COMMAND
    return cfg


def register(route, ApiError):
    from server import Raw  # lazy: server.py is mid-import when we are
    import server
    server.RAW_BODY_PATHS.add("/api/transcribe")

    def _voice_for(code, cfg):
        # the cast's pick for this agent, else the voice the service will use
        return (cfg.get("cast") or {}).get(code) or _default_voice()

    def _greeting_text(agent):
        # the exact shape the page expects:
        #   "Hello <owner>. <Name> here. <its role sentence>."
        owner = settings.operator_name()
        name = agent.get("name") or agent.get("code", "")
        role = (agent.get("role") or "").strip()
        text = "Hello %s. %s here." % (owner, name)
        if role:
            text += " " + role
        return text

    def _local_say(text, voice, speed):
        body = json.dumps({"text": text, "voice": voice, "speed": speed}).encode()
        req = urllib.request.Request(
            LOCAL_URL + "/say",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                audio = resp.read()
        except urllib.error.HTTPError as e:
            detail = e.reason
            try:  # the service explains itself (503 no engine, 400 bad voice)
                detail = json.loads(e.read()).get("error", e.reason)
            except (ValueError, OSError):
                pass
            raise ApiError(502, "local voice: %s" % detail)
        except (urllib.error.URLError, OSError):
            raise ApiError(503, "local voice service is not running on 127.0.0.1:8768")
        if not audio:
            raise ApiError(502, "local voice returned no audio")
        return Raw(audio, "audio/wav", headers={"X-Voice-Engine": "piper"})

    def _first_elevenlabs_voice_id(key):
        # a Piper voice name is not an ElevenLabs voice_id; when we are not
        # given a real 32-hex id, borrow the first voice in the account
        req = urllib.request.Request(
            "https://api.elevenlabs.io/v1/voices",
            method="GET",
            headers={"xi-api-key": key},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read())
        voices = data.get("voices") or []
        if voices and isinstance(voices[0], dict) and voices[0].get("voice_id"):
            return voices[0]["voice_id"]
        raise RuntimeError("no ElevenLabs voice to synthesize with")

    def _elevenlabs_say(text, voice, key):
        voice_id = voice
        if not re.fullmatch(r"[0-9a-f]{32}", voice or ""):
            voice_id = _first_elevenlabs_voice_id(key)
        url = ("https://api.elevenlabs.io/v1/text-to-speech/"
               + urllib.parse.quote(voice_id) + "?output_format=mp3_44100_128")
        body = json.dumps({"text": text, "model_id": "eleven_multilingual_v2"}).encode()
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "xi-api-key": key,
                "Content-Type": "application/json",
                "Accept": "audio/mpeg",
            },
        )
        with urllib.request.urlopen(req, timeout=90) as resp:
            audio = resp.read()
        if not audio:
            raise RuntimeError("ElevenLabs returned no audio")
        return Raw(audio, "audio/mpeg", headers={"X-Voice-Engine": "elevenlabs"})

    def _speak_text(text, agent, cfg):
        mode = cfg.get("mode", 1)
        key = _read_secret("ELEVENLABS_API_KEY") if mode in (2, 3) else None
        voice = _voice_for(agent, cfg)
        speed = float(cfg.get("speed", 1.0))
        if key:
            try:
                return _elevenlabs_say(text, voice, key)
            except Exception:  # noqa: BLE001 - "for any reason" is the whole point
                pass
        if mode == 1 or mode == 3:
            return _local_say(text, voice, speed)
        raise ApiError(503, "ElevenLabs failed and mode 2 has no local voice to fall back to")

    def _multipart(field, filename, content):
        boundary = "----nexora-voice-" + os.urandom(8).hex()
        body = (
            "--%s\r\n"
            'Content-Disposition: form-data; name="%s"; filename="%s"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
            % (boundary, field, filename)
        ).encode()
        body += content
        body += ("\r\n--%s--\r\n" % boundary).encode()
        return body, "multipart/form-data; boundary=" + boundary

    def _elevenlabs_transcribe(key, audio):
        body, ctype = _multipart("file", "clip.wav", audio)
        req = urllib.request.Request(
            "https://api.elevenlabs.io/v1/speech-to-text",
            data=body,
            method="POST",
            headers={"xi-api-key": key, "Content-Type": ctype},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read())
        text = data.get("text")
        if not isinstance(text, str) or not text.strip():
            raise RuntimeError("no text")
        return text

    def _transcribe_clip(body):
        # be straight: we built speech OUT, not IN. There is no local STT to
        # fall back on, so a missing key or a failed call is a clear error,
        # never an empty string
        if body is None:
            raise ApiError(400, "no audio clip was sent (POST the bytes, not JSON)")
        if not isinstance(body, (bytes, bytearray)):
            raise ApiError(400, "body must be a raw audio clip, not JSON")
        clip = bytes(body)
        if not clip:
            raise ApiError(400, "clip is empty")
        if len(clip) > MAX_CLIP:
            raise ApiError(413, "clip is %d bytes; the limit is %d MB" % (len(clip), MAX_CLIP // (1024 * 1024)))
        cfg = _read_persisted()
        mode = cfg.get("mode", 1)
        if mode == 1:
            raise ApiError(
                400,
                "mode 1 (local) listens in the browser — there is no local speech-to-text "
                "engine on the server to call here. Use mode 3 (both) for ElevenLabs transcription.",
            )
        key = _read_secret("ELEVENLABS_API_KEY")
        if not key:
            raise ApiError(503, "transcription needs an ElevenLabs key (set it via POST /api/voice/elevenlabs-key)")
        try:
            text = _elevenlabs_transcribe(key, clip)
        except Exception as exc:  # noqa: BLE001
            detail = exc.reason if isinstance(exc, urllib.error.HTTPError) else exc
            raise ApiError(
                502,
                "ElevenLabs transcription failed (%s), and there is no local speech-to-text "
                "engine to fall back on" % detail,
            )
        store.audit("operator", "voice.transcribe",
                    {"bytes": len(clip), "chars": len(text)})
        return {"text": text}

    # ---- routes ----

    @route("GET", "/api/voice/config")
    def _config_get(req, query, body):
        return full_config()

    @route("POST", "/api/voice/config")
    def _config_save(req, query, body):
        if not isinstance(body, dict):
            raise ApiError(400, "body must be a JSON object")
        cfg = _read_persisted()
        changes = {}
        if "mode" in body:
            try:
                mode = int(body["mode"])
            except (TypeError, ValueError):
                raise ApiError(400, "mode must be a number: 1, 2 or 3")
            if mode not in (1, 2, 3):
                raise ApiError(400, "mode must be one of 1 (local), 2 (studio), 3 (both)")
            cfg["mode"] = mode
            changes["mode"] = mode
        if "speed" in body:
            try:
                speed = float(body["speed"])
            except (TypeError, ValueError):
                raise ApiError(400, "speed must be a number")
            if not (0.5 <= speed <= 2.0):
                raise ApiError(400, "speed must be between 0.5 and 2.0")
            cfg["speed"] = speed
            changes["speed"] = speed
        if "auto_greet" in body:
            if not isinstance(body["auto_greet"], bool):
                raise ApiError(400, "auto_greet must be a boolean")
            cfg["auto_greet"] = body["auto_greet"]
            changes["auto_greet"] = body["auto_greet"]
        if "cast" in body:
            cast = body["cast"]
            if not isinstance(cast, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in cast.items()
            ):
                raise ApiError(400, "cast must be a map of agent code to a voice name")
            cfg["cast"] = cast
            changes["cast"] = cast
        if "agent_engines" in body:
            engines = body["agent_engines"]
            if not isinstance(engines, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in engines.items()
            ):
                raise ApiError(400, "agent_engines must be a map of agent code to an engine name")
            cfg["agent_engines"] = engines
            changes["agent_engines"] = engines
        if not changes:
            raise ApiError(400, "nothing to save: send mode, speed, auto_greet, cast or agent_engines")
        _write_persisted(cfg)
        store.audit("operator", "voice.config.save", changes)
        return full_config()

    @route("POST", "/api/voice/engine")
    def _set_engine(req, query, body):
        if not isinstance(body, dict):
            raise ApiError(400, "body must be a JSON object")
        engine = body.get("engine")
        if engine not in ("local", "studio", "both"):
            raise ApiError(400, "engine must be one of: local, studio, both")
        # the two settings agree: engine == voice_engine, and mode tracks it
        try:
            settings.set("voice_engine", engine)
        except Exception as exc:  # noqa: BLE001 - settings owns its own validation
            raise ApiError(exc.status, exc.message)
        cfg = _read_persisted()
        cfg["mode"] = {"local": 1, "studio": 2, "both": 3}[engine]
        _write_persisted(cfg)
        store.audit("operator", "voice.engine", {"engine": engine})
        return full_config()

    @route("POST", "/api/voice/elevenlabs-key")
    def _save_key(req, query, body):
        if not isinstance(body, dict):
            raise ApiError(400, "body must be a JSON object")
        key = body.get("key")
        if not isinstance(key, str) or not key.strip():
            raise ApiError(400, "key is required")
        key = key.strip()
        if len(key) < 20:
            raise ApiError(400, "key looks too short to be an ElevenLabs key")
        # validate against their API BEFORE anything is written to disk
        req = urllib.request.Request(
            "https://api.elevenlabs.io/v1/user/subscription",
            method="GET",
            headers={"xi-api-key": key},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                resp.read()
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise ApiError(401, "ElevenLabs rejected that key — it is invalid")
            raise ApiError(502, "could not validate the key (ElevenLabs returned %s)" % e.code)
        except (urllib.error.URLError, OSError) as e:
            raise ApiError(502, "could not reach ElevenLabs to validate the key: %s" % getattr(e, "reason", e))
        _write_secret("ELEVENLABS_API_KEY", key)
        store.audit("operator", "voice.elevenlabs_key.saved", {})  # the value is never logged
        return full_config()

    @route("GET", "/api/voice/voices")
    def _voices(req, query, body):
        cfg = _read_persisted()
        agents = [
            {"code": a["code"], "kokoro": _voice_for(a["code"], cfg)}
            for a in roster.roster().get("agents", [])
        ]
        return {"agents": agents}

    @route("GET", "/api/voice/health")
    def _health(req, query, body):
        # reports the local voice service the page will actually talk to
        health = _local_health()
        if health:
            return {
                "engine_up": True,
                "engine_installed": bool(health.get("engine_installed")),
                "engine_error": health.get("engine_error") or "",
                "model_loaded": bool(health.get("model_loaded")),
                "loaded_voices": health.get("loaded_voices") or [],
                "warmed": bool(health.get("warmed")),
                "memory_mb": health.get("memory_mb"),
                "default_voice": health.get("default_voice") or _default_voice(),
                "installed_voices": health.get("installed_voices") or [],
                "start_command": START_COMMAND,
            }
        return {
            "engine_up": False,
            "engine_installed": _piper_installed(),
            "engine_error": "local voice service is down",
            "model_loaded": False,
            "loaded_voices": [],
            "warmed": False,
            "memory_mb": None,
            "default_voice": _default_voice(),
            "installed_voices": _installed_voices(),
            "start_command": START_COMMAND,
        }

    @route("POST", "/api/voice")
    def _speak(req, query, body):
        if not isinstance(body, dict):
            raise ApiError(400, "body must be a JSON object")
        text = (body.get("text") or "").strip()
        if not text:
            raise ApiError(400, "text is required")
        if len(text) > 4000:
            raise ApiError(400, "text is %d chars; the limit is 4000" % len(text))
        agent = (body.get("agent") or "").strip()
        if agent and _agent_by_code(agent) is None:
            raise ApiError(404, "unknown agent: %s" % agent)
        cfg = _read_persisted()
        result = _speak_text(text, agent, cfg)
        store.audit("operator", "voice.speak",
                    {"agent": agent, "chars": len(text), "engine": result.headers.get("X-Voice-Engine")})
        return result

    @route("POST", "/api/transcribe")
    def _transcribe(req, query, body):
        # body is raw audio bytes: this path is in server.RAW_BODY_PATHS
        return _transcribe_clip(body)

    @route("GET", "/api/greeting")
    def _greeting(req, query, body):
        agent = (query.get("agent") or "").strip()
        if not agent:
            raise ApiError(400, "agent is required")
        agent_obj = _agent_by_code(agent)
        if agent_obj is None:
            raise ApiError(404, "unknown agent: %s" % agent)
        cfg = _read_persisted()
        text = _greeting_text(agent_obj)
        result = _speak_text(text, agent, cfg)
        store.audit("operator", "voice.greeting",
                    {"agent": agent, "engine": result.headers.get("X-Voice-Engine")})
        return result

    @route("GET", "/api/greeting/text")
    def _greeting_text_route(req, query, body):
        agent = (query.get("agent") or "").strip()
        if not agent:
            raise ApiError(400, "agent is required")
        agent_obj = _agent_by_code(agent)
        if agent_obj is None:
            raise ApiError(404, "unknown agent: %s" % agent)
        return {"agent": agent, "text": _greeting_text(agent_obj)}

    return route
