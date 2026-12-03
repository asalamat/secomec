"""Voice: speech out through a local engine or ElevenLabs. Speech IN needs ElevenLabs.

The local engine is a separate service (prompt 19, optional) on 127.0.0.1:8768;
this module never imports it.
"""
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import roster
import settings
import store

CONF = store.DATA / "voice.json"
SECRETS = store.DATA / "secrets.env"
LOCAL = "http://127.0.0.1:8768"
EL = "https://api.elevenlabs.io/v1"
EL_VOICE = "21m00Tcm4TlvDq8ikWAM"
DEFAULT_LOCAL_VOICE = "en_US-amy-medium"
MAX_AUDIO = 12 * 1024 * 1024
MAX_TEXT = 2000
CODE_RE = re.compile(r"^[A-Za-z0-9]{2,4}$")
VOICE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")

MODES = {
    "1": {"name": "Local", "tags": ["private", "free"], "note": "You speak in the browser; the crew answers with the local voice service."},
    "2": {"name": "Studio", "tags": ["ElevenLabs"], "note": "You speak in the browser; the crew answers with ElevenLabs."},
    "3": {"name": "Both", "tags": ["ElevenLabs", "full"], "note": "ElevenLabs both transcribes you and answers."},
}
ENGINE_TO_MODE = {"local": 1, "studio": 2, "both": 3}
MODE_TO_ENGINE = {v: k for k, v in ENGINE_TO_MODE.items()}
_windows_cache = {}


def _conf():
    c = {"mode": 1, "speed": 1.0, "auto_greet": True, "cast": {}}
    try:
        c.update(json.loads(CONF.read_text()))
    except (OSError, ValueError):
        pass
    c["mode"] = int(c["mode"]) if str(c.get("mode")).isdigit() else 1  # a NUMBER: the page compares it numerically
    return c


def _save(c):
    CONF.parent.mkdir(parents=True, exist_ok=True)
    CONF.write_text(json.dumps(c, indent=1))


def _key():
    for line in roster._read(SECRETS).splitlines():
        if line.startswith("ELEVENLABS_API_KEY="):
            return line.split("=", 1)[1].strip()
    return ""


def _http(url, data=None, headers=None, timeout=20, method=None):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, dict(r.headers), r.read()


def _piper_health():
    out = {"installed": (Path.home() / "nexora-voice" / "voice-server.py").exists(), "up": False, "loading": False,
           "error": None, "voices": [], "voice_names": {}, "engine": "piper"}
    try:
        _, _, b = _http(LOCAL + "/health", timeout=1.5)
        h = json.loads(b or b"{}")
        if h.get("engine_installed") is False:
            out["error"] = "Piper speech is missing from the local voice service."
            return out
        out["loading"] = not h.get("loaded", h.get("model_loaded", True))
        _, _, vb = _http(LOCAL + "/voices", timeout=2)
        v = json.loads(vb)
        out["voices"] = v.get("voices", v) if isinstance(v, dict) else v
        out["up"] = bool(out["voices"])
        if not out["up"]:
            out["error"] = "The local voice service has no speech voices installed."
    except (urllib.error.URLError, OSError, ValueError) as e:
        out["error"] = None if not out["installed"] else "The local voice service is not answering: %s" % getattr(e, "reason", e)
    return out


def _windows_speech(operation, payload=None):
    shell = shutil.which("powershell.exe")
    if not shell:
        raise OSError("Windows PowerShell is unavailable")
    script = Path(__file__).with_name("voice_windows.ps1")
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-File", str(script), "-Operation", operation],
        input=json.dumps(payload).encode("ascii") if payload is not None else b"",
        capture_output=True, timeout=90 if operation == "transcribe" else 45,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode:
        raise OSError("Windows Speech could not complete the request")
    return result.stdout


def _windows_health():
    now = time.monotonic()
    if _windows_cache.get("expires", 0) > now:
        return _windows_cache["data"]
    result = {"installed": False, "up": False, "loading": False, "voices": [],
              "voice_names": {}, "recognition": False, "engine": "windows", "error": None}
    try:
        report = json.loads(_windows_speech("describe"))
        names = {"windows-" + hashlib.sha256(name.encode()).hexdigest()[:16]: name for name in report["voices"]}
        result.update(installed=bool(names), up=bool(names), voices=list(names), voice_names=names,
                      recognition=report["recognition"])
        if not names:
            result["error"] = "Windows has no speech voices installed."
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError):
        result["error"] = "Windows Speech could not be started."
    _windows_cache.update(expires=now + 60, data=result)
    return result


def local_health():
    piper = _piper_health()
    return _windows_health() if os.name == "nt" and not piper["up"] else piper


def _default_voice(health):
    return next(iter(health["voices"]), DEFAULT_LOCAL_VOICE) if health["engine"] == "windows" else DEFAULT_LOCAL_VOICE


def config():
    c, h = _conf(), local_health()
    agents = roster.roster()["agents"]
    default = _default_voice(h)
    cast = {a["code"]: c["cast"].get(a["code"], default) for a in agents}
    return {"mode": c["mode"], "modes": MODES, "speed": c["speed"], "auto_greet": bool(c["auto_greet"]), "cast": cast,
            "el_key_present": bool(_key()), "engine_installed": h["installed"], "engine_up": h["up"],
            "engine_loading": h["loading"], "engine_error": h["error"], "engine_voices": h["voices"],
            "start_command": "Install a voice in Windows speech settings." if os.name == "nt" else "systemctl --user start nexora-voice.service",
            "piper_voices": h["voices"], "engine_label": "Windows Speech" if h["engine"] == "windows" else "Piper",
            "engine_voice_names": h["voice_names"],
            "agent_engines": {a["code"]: h["engine"] for a in agents}}


def _local_say(text, voice, speed):
    status, _, audio = _http(LOCAL + "/say", json.dumps({"text": text, "voice": voice, "speed": speed}).encode(),
                             {"Content-Type": "application/json"}, timeout=60, method="POST")
    return audio


def _el_say(text):
    status, _, audio = _http("%s/text-to-speech/%s" % (EL, EL_VOICE), json.dumps({"text": text, "model_id": "eleven_turbo_v2_5"}).encode(),
                             {"Content-Type": "application/json", "xi-api-key": _key(), "Accept": "audio/mpeg"}, timeout=45, method="POST")
    return audio


def speak(text, code):
    """Returns (audio, content_type, engine). Modes 2 and 3 FALL BACK to the local
    voice whenever ElevenLabs fails for any reason; which engine spoke is reported."""
    c = _conf()
    if c["mode"] in (2, 3) and _key():
        try:
            return _el_say(text), "audio/mpeg", "elevenlabs"
        except (urllib.error.URLError, OSError, ValueError):
            pass
    voice = c["cast"].get(code, DEFAULT_LOCAL_VOICE)
    if os.name != "nt":
        return _local_say(text, voice, c["speed"]), "audio/wav", "local"
    if not voice.startswith("windows-"):
        try:
            return _local_say(text, voice, c["speed"]), "audio/wav", "local"
        except (OSError, ValueError):
            pass
    names = _windows_health()["voice_names"]
    name = names.get(voice) or next(iter(names.values()), "")
    audio = _windows_speech("speak", {"text": text, "voice": name, "speed": c["speed"]})
    if not audio.startswith(b"RIFF") or audio[8:12] != b"WAVE":
        raise OSError("Windows Speech returned invalid audio")
    return audio, "audio/wav", "windows"


_VERBS = ("routes", "checks", "brings", "writes", "builds", "finds", "says", "takes", "keeps", "maintains", "drafts",
          "reviews", "tracks", "plans", "sends", "handles", "delivers", "turns", "makes")


def _verb(w):
    lw = w.lower()
    if lw.endswith("ies") and len(lw) > 4:
        return w[:-3] + "y"
    if re.search(r"(sses|shes|ches|xes|zes)$", lw):
        return w[:-2]
    if lw.endswith("s") and not lw.endswith("ss") and len(lw) > 3:
        return w[:-1]
    return w


def greeting_text(code):
    a = roster.by_code(code)
    if not a:
        return None
    s = settings.current()
    owner = (s["display_name"] or s["operator_name"]).split()[0] if (s["display_name"] or s["operator_name"]) else "there"
    role = (a["role"] or "").strip().rstrip(".")
    sentence = ""
    if role:
        first, _, rest = role.partition(" ")
        if first.lower() in ("a", "an", "the"):
            sentence = " I am %s." % (role[0].lower() + role[1:])  # a noun phrase, not a verb phrase
        else:
            # A role line is third person ("Finds things out"); the agent says it as "I find things out".
            # Compound roles ("routes ..., checks it, and brings ...") need every verb converted, but only
            # known verbs: a plural noun after "and" ("tools and skills") must stay as it is.
            rest = re.sub(r"\b(%s)\b" % "|".join(_VERBS), lambda m: _verb(m.group(1)), rest)
            sentence = " I %s%s." % (_verb(first[0].lower() + first[1:]), (" " + rest) if rest else "")
    return "Hello %s. %s here.%s" % (owner, a["short"], sentence)


def _multipart(fields, file_name, file_bytes, ctype):
    b = "----nexora" + secrets.token_hex(8)
    parts = []
    for k, v in fields.items():
        parts.append(('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (b, k, v)).encode())
    parts.append(('--%s\r\nContent-Disposition: form-data; name="file"; filename="%s"\r\nContent-Type: %s\r\n\r\n' % (b, file_name, ctype)).encode()
                 + file_bytes + b"\r\n")
    parts.append(("--%s--\r\n" % b).encode())
    return b"".join(parts), "multipart/form-data; boundary=" + b


def register(route, ApiError):
    import server
    from server import Raw
    server.RAW_BODY_PATHS.add("/api/transcribe")  # the page posts a recorded blob, not JSON

    @route("GET", "/api/voice/config")
    def get_config(req, query, body):
        return config()

    @route("POST", "/api/voice/config")
    def post_config(req, query, body):
        c = _conf()
        if "mode" in body:
            m = body["mode"]
            if isinstance(m, bool) or not isinstance(m, int) or m not in (1, 2, 3):
                raise ApiError(400, "mode must be the number 1, 2 or 3")
            if m in (2, 3) and not _key():
                raise ApiError(400, "Modes 2 and 3 need an ElevenLabs key first")
            c["mode"] = m
        if "speed" in body:
            try:
                sp = float(body["speed"])
            except (TypeError, ValueError):
                raise ApiError(400, "speed must be a number")
            if not 0.5 <= sp <= 2.0:
                raise ApiError(400, "speed must be between 0.5 and 2.0")
            c["speed"] = sp
        if "auto_greet" in body:
            c["auto_greet"] = bool(body["auto_greet"])
        if "cast" in body:
            if not isinstance(body["cast"], dict):
                raise ApiError(400, "cast must be an object of agent code to voice")
            for k, v in body["cast"].items():
                if not CODE_RE.match(str(k)) or not isinstance(v, str) or not VOICE_RE.match(v):
                    raise ApiError(400, "Invalid cast entry for %r" % k)
            c["cast"].update(body["cast"])
        _save(c)
        store.audit("operator", "voice.config", {k: body[k] for k in body if k != "cast"})
        return config()

    @route("POST", "/api/voice/engine")
    def post_engine(req, query, body):
        eng = body.get("engine")
        if eng not in ENGINE_TO_MODE:
            raise ApiError(400, "engine must be one of: " + ", ".join(ENGINE_TO_MODE))
        if eng != "local" and not _key():
            raise ApiError(400, "That engine needs an ElevenLabs key first")
        c = _conf()
        c["mode"] = ENGINE_TO_MODE[eng]
        _save(c)
        store.save_settings({"voice_engine": eng})
        store.audit("operator", "voice.engine", {"engine": eng})
        return config()

    @route("POST", "/api/voice/elevenlabs-key")
    def post_key(req, query, body):
        key = body.get("key")
        if not isinstance(key, str) or not re.match(r"^[A-Za-z0-9_-]{16,200}$", key.strip()):
            raise ApiError(400, "That does not look like an ElevenLabs key")
        key = key.strip()
        try:
            _http(EL + "/user", headers={"xi-api-key": key}, timeout=15)  # validated against their API before saving
        except urllib.error.HTTPError as e:
            raise ApiError(400, "ElevenLabs rejected that key (HTTP %d)" % e.code)
        except (urllib.error.URLError, OSError):
            raise ApiError(502, "Could not reach ElevenLabs to check the key")
        SECRETS.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(SECRETS, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("ELEVENLABS_API_KEY=%s\n" % key)
        os.chmod(SECRETS, 0o600)
        store.audit("operator", "voice.key_saved", {})  # the key itself is never logged
        return config()

    @route("GET", "/api/voice/voices")
    def get_voices(req, query, body):
        cast = _conf()["cast"]
        default = _default_voice(local_health())
        # The page reads the key "kokoro" for historical reasons; it holds our engine's voice.
        return {"agents": [{"code": a["code"], "kokoro": cast.get(a["code"], default)}
                           for a in roster.roster()["agents"]]}

    @route("GET", "/api/voice/health")
    def get_health(req, query, body):
        return {"local": local_health(), "elevenlabs_key": bool(_key()), "windows_wav": os.name == "nt"}

    def audio_for(text, code):
        try:
            audio, ctype, eng = speak(text, code)
        except (OSError, subprocess.TimeoutExpired, ValueError):
            if os.name == "nt":
                raise ApiError(503, "Windows Speech could not generate audio. Check the installed voices in Windows speech settings.")
            raise ApiError(503, "The local voice service is not running. Start it with: systemctl --user start nexora-voice.service")
        return Raw(audio, ctype, {"X-Voice-Engine": eng})

    @route("POST", "/api/voice")
    def post_voice(req, query, body):
        text, code = body.get("text"), body.get("agent")
        if not isinstance(text, str) or not text.strip():
            raise ApiError(400, "text is required")
        if not isinstance(code, str) or not CODE_RE.match(code):
            raise ApiError(400, "agent must be an agent code")
        return audio_for(text[:MAX_TEXT], code)

    @route("POST", "/api/transcribe")
    def transcribe(req, query, body):
        if len(body) > MAX_AUDIO:
            raise ApiError(413, "Audio clips are limited to 12 MB")
        if not body:
            raise ApiError(400, "No audio was received")
        c = _conf()
        ctype = (req.headers.get("Content-Type") or "audio/webm").split(";")[0]
        # Modes 2 and 3 use ElevenLabs when a key is saved and fall back to the local
        # engine if it fails; mode 1 never leaves the machine.
        if c["mode"] in (2, 3) and _key():
            try:
                data, mp = _multipart({"model_id": "scribe_v1"}, "clip." + ctype.split("/")[-1], body, ctype)
                _, _, out = _http(EL + "/speech-to-text", data, {"xi-api-key": _key(), "Content-Type": mp}, timeout=60, method="POST")
                return {"text": json.loads(out).get("text", ""), "engine": "elevenlabs"}
            except (urllib.error.URLError, OSError, ValueError):
                pass
        failure = None
        try:
            _, _, out = _http(LOCAL + "/transcribe", body, {"Content-Type": ctype}, timeout=90, method="POST")
            return {"text": json.loads(out).get("text", ""), "engine": "local"}
        except urllib.error.HTTPError as e:
            with e:
                try:
                    failure = json.loads(e.read()).get("error", "")
                except ValueError:
                    failure = ""
        except (OSError, ValueError):
            pass
        if os.name == "nt":
            if ctype not in ("audio/wav", "audio/x-wav"):
                raise ApiError(415, "Windows speech recognition needs a WAV recording. Refresh SOCOMEC before recording again.")
            if not _windows_health()["recognition"]:
                raise ApiError(503, "Install a Windows speech recognition language pack in Windows speech settings.")
            try:
                result = json.loads(_windows_speech("transcribe", {"audio": base64.b64encode(body).decode("ascii")}))
            except (OSError, subprocess.TimeoutExpired, ValueError):
                raise ApiError(502, "Windows Speech could not transcribe this recording.")
            return {"text": result.get("text", ""), "engine": "windows"}
        if failure is None:
            raise ApiError(503, "The local voice service is not running. Start it with: systemctl --user start nexora-voice.service")
        raise ApiError(502, "The local speech recogniser could not read that clip. %s" % failure)

    @route("GET", "/api/greeting")
    def greeting(req, query, body):
        code = query.get("agent", "")
        txt = greeting_text(code) if CODE_RE.match(code) else None
        if not txt:
            raise ApiError(404, "No such agent")
        return audio_for(txt, code)

    @route("GET", "/api/greeting/text")
    def greeting_t(req, query, body):
        code = query.get("agent", "")
        txt = greeting_text(code) if CODE_RE.match(code) else None
        if not txt:
            raise ApiError(404, "No such agent")
        return {"text": txt, "auto_greet": bool(_conf()["auto_greet"])}
