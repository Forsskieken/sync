#!/usr/bin/env python3
"""
Browsertest van sync.html in headless Chromium, tegen een nagebootste server.

Uitvoeren:  python3 -m unittest discover -s tests -v
Zonder chromium op het systeem worden de tests overgeslagen, niet gefaald.

Regressie: de pagina laadde bij precies een losse srt de cues niet. fillSubs()
start loadSub() en loadEmbeddedTracks() vlak na elkaar; die laatste hoogde
hetzelfde volgnummer op, waardoor het srt-antwoord altijd als "verlaten" werd
weggegooid. Lijst leeg, geen foutmelding. De data hieronder is kunstmatig maar
bevat de lastige kenmerken uit het echte geval: cues niet op volgorde en
overlappend, HTML in de tekst, een ingebed spoor naast de losse srt.
"""
import atexit
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import unittest
import urllib.parse
from pathlib import Path

HTML = Path(__file__).resolve().parent.parent / "sync.html"
CHROMIUM = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")

VIDEO = "/media/demo/Serie S01E01.mkv"
SRT = "/media/demo/Serie S01E01.- 1x01 - Pilot.en.srt"
SYNC = "/media/demo/Serie S01E01.SYNC.en.srt"
SYNCED = "/media/demo/Serie S01E01.SYNCED.en.srt"
CUES = [
    {"start": 1000, "end": 3000, "text": "<font color=\"#ffff00\" size=14>Eerste</font>"},
    {"start": 9161, "end": 11360, "text": "Tweede"},
    # Begint later dan de vorige maar staat ervoor en overlapt: niet gesorteerd.
    {"start": 10000, "end": 11500, "text": "www.example.invalid"},
    {"start": 5000, "end": 6000, "text": "Te vroeg geplaatst"},
]
SESSION = {
    "playing": True, "session_id": "s1", "device": "Browser", "item_id": "item-1",
    "name": "Serie S01E01", "position_ms": 2000, "runtime_ms": 60000, "paused": True,
    "subtitle_index": 0, "video_path": VIDEO,
    "subtitles": [{"path": SRT, "name": Path(SRT).name, "language": "eng",
                   "lang_source": "name", "lang_origin": "uit .en", "display": "Engels",
                   "forced": False, "hearing_impaired": False, "tag": ".en", "role": "original",
                   "key": "eng|0|0", "synced_name": Path(SYNCED).name}],
}


def entry(path, role, **extra):
    """one item of the subtitle list, as the server gives it"""
    return {**SESSION["subtitles"][0], "path": path, "name": Path(path).name, "role": role, **extra}


def track(tid, **extra):
    return {"id": tid, "type": "subtitles", "codec": "SubRip/SRT", "language": "eng", "language_display": "Engels",
            "editable": True, "default": False, "forced": False, "hearing_impaired": False, "name": "English",
            "own": False, "key": "eng|0|0", "ass": False, "synced_name": Path(SYNCED).name, **extra}


def queued(state="waiting", **extra):
    return {"id": "a" * 16, "video": VIDEO, "key": "eng|0|0", "name": "Serie S01E01", "state": state,
            "error": None, "track_name": "English SYNCED", "replaced": 2, "verified": True, "finished": 1800000000,
            "waiting_for": "TV", "waiting_reason": "playing", "job": None, "created": 1, "eta_s": None,
            "percent": None, **extra}
TRACKS = {
    "path": VIDEO, "size": 1000, "lang_buttons": [], "lang_more": [],
    "tracks": [{"id": 2, "type": "subtitles", "codec": "SubRip/SRT", "language": "rum",
                "language_display": "Roemeens", "editable": True, "default": True,
                "forced": False, "hearing_impaired": False, "name": None, "own": False,
                "key": "ron|0|0", "ass": False, "synced_name": "Serie S01E01.SYNCED.ro.srt"}],
}
EMB_CUES = [{"start": 500, "end": 1500, "text": "Ingebed"}]


def _handler(session):
    class H(http.server.BaseHTTPRequestHandler):
        def _send(self, body, ctype="application/json"):
            b = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            p = self.path.split("?")[0]
            after = self.server.saved and self.server.idle        # the TV stopped after the save
            if after and p == "/api/session":
                self._send({"playing": False})
            elif after and p == "/api/browse":
                self._send({"path": "/media/demo", "parent": "/media", "dirs": [], "videos": [
                    {"name": Path(VIDEO).name, "path": VIDEO, "subtitles": session["subtitles"]
                     + [entry(SYNCED, "synced", embed_status=self.server.idle)]}]})
            elif p in ("/", "/sync.html"):
                self._send(self.server.page, "text/html; charset=utf-8")
            elif p == "/api/session":
                saved = [entry(SYNCED, "synced", embed_status="waiting")] if self.server.saved else []
                self._send({**session, "subtitles": (self.server.subs or session["subtitles"]) + saved})
            elif p == "/api/pending":
                answers = self.server.pending
                self._send({"items": answers.pop(0) if len(answers) > 1 else answers[0]})
            elif p == "/api/browse":
                self._send({"path": "/media/demo", "parent": "/media", "dirs": [], "videos": [
                    {"name": Path(VIDEO).name, "path": VIDEO, "subtitles": self.server.subs or session["subtitles"]}]})
            elif p == "/api/subtitle":
                path = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)["path"][0]
                self._send({"path": path, "name": Path(path).name, "cues": CUES})
            elif p == "/api/mkv/tracks":
                self._send(self.server.tracks)
            elif p == "/api/video/info":
                self._send({"fps": 23.976})
            elif p == "/api/align/job":
                self._send(self.server.align_job)
            elif p == "/api/align/where":
                self._send({"place": "remote", "label": "GPU", "method": "window"})
            elif p == "/api/mkv/job":
                self._send({"id": "e1", "state": "done", "percent": 100, "kind": "replace-sub"})
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):
            p = self.path.split("?")[0]
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.server.posts.append((p, json.loads(body) if body else None))
            if p == "/api/mkv/extract":
                self._send({"job": {"id": "j1", "state": "done", "percent": 100,
                                    "cues": EMB_CUES}})
            elif p == "/api/align/start":
                self._send({"job": "a1", "source": "srt"})
            elif p == "/api/sync/begin":
                self._send({"sync": SYNC, "created": True, "key": "eng|0|0", "synced_name": Path(SYNCED).name})
            elif p == "/api/sync/save":
                if self.server.stale_refusals and not self.server.posts[-1][1].get("stale_ok"):
                    self.server.stale_refusals -= 1
                    b = json.dumps({"detail": {"code": "stale_confirm"}}).encode()
                    self.send_response(409)
                    self.end_headers()
                    self.wfile.write(b)
                    return
                if self.server.ass_refusals and not self.server.posts[-1][1].get("confirm"):
                    self.server.ass_refusals -= 1
                    b = json.dumps({"detail": {"code": "ass_confirm", "track": 2}}).encode()
                    self.send_response(409)
                    self.end_headers()
                    self.wfile.write(b)
                    return
                self.server.saved = True
                self._send({"saved": SYNCED, "sync": SYNC, "role": "synced", "key": "eng|0|0",
                            "synced_name": Path(SYNCED).name, "embed": self.server.embed or
                            {"pending": "a" * 16, "state": "playing", "device": "TV", "replaces": None}})
            elif p == "/api/pending/cancel":
                self._send({"ok": True})
            elif p == "/api/item/refresh":
                self._send(self.server.item_answer)
            elif p == "/api/player/refresh":
                self._send(self.server.refresh_answer)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *a):
            pass
    return H


# What /api/align/job answers: cue 0 and 3 moved, 1 is an advert, 2 too unsure.
ALIGN_JOB = {
    "id": "a1", "state": "done", "percent": 100, "phase": None, "error": None, "place": "local-cpu",
    "place_label": "this machine (GPU machine onbereikbaar)", "reason": "GPU machine onbereikbaar", "total": 4, "done": 4,
    # the cues as the server read them from disk; the rows below belong to these
    "cues": CUES,
    "rows": [
        {"i": 0, "start": 6850, "end": 8400, "state": "verschoven", "shift": 5850, "reason": ""},
        {"i": 1, "start": 9161, "end": 11360, "state": "niet_gesproken", "shift": 0, "reason": ""},
        {"i": 2, "start": 10000, "end": 11500, "state": "onzeker", "shift": 0, "reason": ""},
        {"i": 3, "start": 10850, "end": 12400, "state": "verschoven", "shift": 5850, "reason": ""},
    ],
}

# Wordt in de pagina gezet; leest na `wait` ms de toestand uit en zet die als
# <pre id=probe> in de DOM, die --dump-dom dan meeneemt. Virtuele tijd van
# Chromium versnelt de setTimeouts en de 1-seconde-poll van de pagina.
PROBE = """<script>
window.__errs=[];
addEventListener('error',e=>__errs.push(e.message));
addEventListener('unhandledrejection',e=>__errs.push(String(e.reason)));
@@SCRIPT@@
setTimeout(()=>{const p=document.createElement('pre');p.id='probe';
p.textContent=JSON.stringify({errs:__errs,base:S.base.length,
rows:document.querySelectorAll('#cueList .cue').length,
first:(document.querySelector('#cueList .cue .x')||{}).textContent||null,
extra:(()=>{try{return %s}catch(e){return 'EXC '+e.message}})()});
document.body.appendChild(p)},@@WAIT@@);
</script>"""


# Without a browser the tests of the page are skipped, and a run that ends in "OK" then says
# nothing about the page. So say it on the last line; SYNC_REQUIRE_BROWSER=1 makes it an error.
REQUIRE_BROWSER = os.environ.get("SYNC_REQUIRE_BROWSER", "") == "1"
if not CHROMIUM and not REQUIRE_BROWSER:
    atexit.register(lambda: print("NOT TESTED: sync.html (no chromium found); the browser tests were skipped. "
                                  "Set SYNC_REQUIRE_BROWSER=1 to make this a failure.", file=sys.stderr))


@unittest.skipUnless(CHROMIUM or REQUIRE_BROWSER, "chromium not found: sync.html is not tested")
class SyncHtml(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not CHROMIUM:
            raise RuntimeError("SYNC_REQUIRE_BROWSER=1 and no chromium found: sync.html cannot be tested")

    def run_page(self, script="", wait=4000, query="", extra="null", refresh_answer=None, align_job=None, embed=None, item_answer=None,
                 subs=None, tracks=None, pending=None, ass_refusals=0, idle=None, stale_refusals=0):
        probe = (PROBE.replace("%s", extra).replace("@@SCRIPT@@", script).replace("@@WAIT@@", str(wait)))
        page = HTML.read_text(encoding="utf-8").replace("</body>", probe + "</body>")
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _handler(SESSION))
        srv.page = page.encode()
        srv.posts = []
        srv.align_job = align_job or ALIGN_JOB
        srv.embed = embed
        srv.saved, srv.subs, srv.tracks, srv.ass_refusals = False, subs, tracks or TRACKS, ass_refusals
        srv.stale_refusals = stale_refusals
        srv.pending = list(pending or [[]])
        srv.idle = idle
        srv.item_answer = item_answer or {"ok": True, "verified": True, "waited_s": 1, "index": 3}
        srv.refresh_answer = refresh_answer or {"ok": True, "method_used": "replay", "index": 3,
                                                "position_ms": 2000, "verified": True}
        self.posts = srv.posts
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            out = subprocess.run(
                [CHROMIUM, "--headless=new", "--no-sandbox", "--disable-gpu",
                 f"--virtual-time-budget={wait + 4000}", "--dump-dom",
                 f"http://127.0.0.1:{srv.server_address[1]}/{query}"],
                capture_output=True, text=True, timeout=90, check=True).stdout
        finally:
            srv.shutdown()
            srv.server_close()
        m = re.search(r'<pre id="probe">(.*?)</pre>', out, re.S)
        self.assertTrue(m, "probe niet in de DOM: pagina liep niet door")
        return json.loads(m.group(1).replace("&quot;", '"').replace("&amp;", "&")
                          .replace("&lt;", "<").replace("&gt;", ">"))

    def test_enige_losse_srt_wordt_automatisch_geladen(self):
        r = self.run_page()
        self.assertEqual(r["errs"], [])
        self.assertEqual(r["base"], len(CUES))
        self.assertEqual(r["rows"], len(CUES))
        # HTML-tags horen uit de getoonde tekst.
        self.assertEqual(r["first"], "Eerste")

    def test_verschuiving_staat_rechts_naast_de_tijdcode(self):
        box = ("(()=>{const q=s=>document.querySelector(s).getBoundingClientRect(),t=q('#tc'),o=q('#offVal');"
               "return {text:document.querySelector('#offVal').textContent,right:o.left>t.right,"
               "row:o.top<t.bottom&&o.bottom>t.top,list:q('#subSel').right<=q('#subBar').right}})()")
        r = self.run_page(extra=box)
        self.assertEqual((r["errs"], r["extra"]["text"]), ([], ""))         # nothing shifted: nothing there
        r = self.run_page("setTimeout(()=>document.querySelector('button[data-d=\"-100\"]').click(),2500);", extra=box)
        self.assertEqual(r["extra"], {"text": "\u22120,100", "right": True, "row": True, "list": True})

    def test_ingebed_spoor_kiezen_toont_cues(self):
        # Na 2 s zijn srt en sporenlijst binnen; dan kiest de gebruiker het
        # ingebedde spoor.
        r = self.run_page(
            "setTimeout(()=>{const s=document.querySelector('#subSel');"
            "s.value='emb:2';s.dispatchEvent(new Event('change'))},2500);", wait=6000)
        self.assertEqual(r["errs"], [])
        self.assertEqual(r["base"], len(EMB_CUES))
        self.assertEqual(r["rows"], len(EMB_CUES))

    def test_srt_kiezen_nadat_sporenlijst_binnen_is(self):
        r = self.run_page(
            "setTimeout(()=>{const s=document.querySelector('#subSel');"
            "s.value='';s.dispatchEvent(new Event('change'));"
            "s.value=%s;s.dispatchEvent(new Event('change'))},2500);" % json.dumps(SRT),
            wait=6000)
        self.assertEqual(r["rows"], len(CUES))

    # ---- uitlijnen en menu
    def click(self, sel):
        return f"document.querySelector({json.dumps(sel)}).click();"

    def test_menu_url_gaat_voor_en_tegels_bewaren(self):
        # ?lead=300 wint van de standaard; een tik op + zet hem 50 hoger en bewaart hem;
        # buiten het bereik wordt geklemd, een onleesbare waarde genegeerd.
        r = self.run_page(
            "setTimeout(()=>{document.querySelector('#set_lead').parentNode.querySelectorAll('button')[1].click();"
            "document.querySelector('#tileMethod').click();document.querySelector('#tileRefresh').click();},800);",
            wait=3000, query="?lead=300&tail=99999&cps=abc&window=10",
            extra="({lead:CFG.lead,tail:CFG.tail,cps:CFG.cps,win:CFG.window_s,refresh:CFG.refresh,"
                  "method:CFG.method,stored:localStorage.getItem('sync.settings'),"
                  "shown:document.querySelector('#set_lead').textContent})")
        self.assertEqual(r["errs"], [])
        x = r["extra"]
        self.assertEqual((x["lead"], x["tail"], x["cps"], x["win"]), (350, 2000, 17, 10))
        self.assertEqual((x["refresh"], x["method"]), (False, "toggle"))
        self.assertEqual(json.loads(x["stored"])["lead"], 350)
        self.assertEqual(x["shown"], "350 ms")

    def test_uitlijnen_overnemen_en_ongedaan_geeft_exact_de_oude_cues(self):
        r = self.run_page(
            "setTimeout(()=>{window.__before=JSON.stringify(S.cues);document.querySelector('#bAlign').click()},2200);"
            "setTimeout(()=>{window.__sum=document.querySelector('#alignSum').textContent;"
            "window.__lab=document.querySelector('#alignTxt').textContent;"
            "window.__rows=document.querySelectorAll('#alignRows .arow').length;"
            "document.querySelector('#bTake').click();window.__after=JSON.stringify(S.cues);"
            "window.__ops=S.ops.length;undo();},5200);",
            wait=8000,
            extra="({before:__before,after:__after,restored:JSON.stringify(S.cues),sum:__sum,lab:__lab,"
                  "rows:__rows,ops:__ops,dirty:S.dirty,res:document.querySelector('#alignRes').className})")
        self.assertEqual(r["errs"], [])
        x = r["extra"]
        self.assertEqual(x["sum"], "2 verschoven \u00b7 1 niet gesproken \u00b7 1 te onzeker")
        self.assertIn("this machine (GPU machine onbereikbaar)", x["lab"])
        self.assertEqual(x["rows"], 4)
        self.assertEqual(x["ops"], 1)                    # Overnemen is één stap
        after = json.loads(x["after"])
        self.assertEqual((after[0]["start"], after[0]["end"]), (6850, 8400))
        self.assertEqual(after[1]["start"], 9161)         # niet gesproken: ongemoeid
        self.assertEqual(json.loads(x["restored"]), json.loads(x["before"]))   # Ongedaan: exact terug
        self.assertFalse(x["dirty"])
        # niets weggeschreven, en de server kreeg de instellingen en de taal mee
        paths = [p for p, _ in self.posts]
        self.assertNotIn("/api/sync/save", paths)
        start = [b for p, b in self.posts if p == "/api/align/start"][0]
        self.assertEqual((start["lang"], start["path"]), ("eng", VIDEO))
        self.assertEqual(start["settings"]["window_ms"], 25000)
        self.assertEqual(start["settings"]["fast_gap"], 700)
        # the server reads the cues from disk: the page names the srt and sends no cues
        self.assertEqual(start["sub_path"], SRT)
        self.assertNotIn("cues", start)
        self.assertNotIn("track_id", start)

    def test_geen_uitlegnotitie_onder_de_uitlijnknop(self):
        # Die tekst hoort er niet: er wordt altijd uitgelijnd op de gekozen ondertitel erboven.
        r = self.run_page("setTimeout(()=>document.querySelector('#bAlign').click(),2200);", wait=4500,
                          extra="({n:document.querySelectorAll('#alignOrigNote').length,"
                                "txt:document.querySelector('#alignBar').textContent})")
        self.assertEqual(r["errs"], [])
        self.assertEqual(r["extra"]["n"], 0)
        self.assertNotIn("origineel op schijf", r["extra"]["txt"])

    def test_hoofdknoppen_onder_de_ondertitelkeuze(self):
        # The four main buttons under the subtitle list, the cue list right after the framerate bar.
        r = self.run_page("", wait=2500, extra="(()=>{const o=[...document.body.querySelectorAll("
                          "'#subBar,#bAlign,#bReset,#bReload,#bSave,#tc,#fpsBox,#cueList')].map(e=>e.id);"
                          "const nxt=document.querySelector('#fpsBox').nextElementSibling;"
                          "return {o, between:[...document.querySelectorAll('body > *')].map(e=>e.id||e.className||e.tagName)"
                          ".join('|')}})()")
        self.assertEqual(r["errs"], [])
        self.assertEqual(r["extra"]["o"], ["subBar", "bAlign", "bReset", "bReload", "bSave", "tc", "fpsBox", "cueList"])

    def test_ingebed_spoor_wordt_bij_nummer_aan_de_server_genoemd(self):
        r = self.run_page(
            "setTimeout(()=>{const s=document.querySelector('#subSel');s.value='emb:2';s.dispatchEvent(new Event('change'))},2500);"
            "setTimeout(()=>{S.subLangChoice={code:'eng'};updateAlignButton();document.querySelector('#bAlign').click()},5500);", wait=9000, extra="({why:alignBlock(),path:S.mkvPath,tid:S.trackId})")
        self.assertEqual(r["errs"], [])
        # (the track in the mock is Romanian; the user taps English, which is what aligning needs)
        start = [b for p, b in self.posts if p == "/api/align/start"][0]
        self.assertEqual((start["path"], start["track_id"]), (VIDEO, 2))
        self.assertNotIn("sub_path", start)
        self.assertNotIn("cues", start)

    def test_overnemen_neemt_de_cues_van_schijf_en_laat_browserwijzigingen_los(self):
        # De gebruiker verschuift eerst in de browser (niet opgeslagen); uitlijnen vertrekt van
        # schijf, dus Overnemen levert de cues van schijf met de nieuwe tijden, zonder die +1 s.
        r = self.run_page(
            "setTimeout(()=>document.querySelector('button[data-d=\"1000\"]').click(),1800);"
            "setTimeout(()=>document.querySelector('#bAlign').click(),2200);"
            "setTimeout(()=>{document.querySelector('#bTake').click();window.__after=JSON.stringify(S.cues)},5200);"
            "setTimeout(()=>undo(),5600);",
            wait=7500, extra="({after:JSON.parse(__after),ops:S.ops.map(o=>o.type),first:S.cues[0].start,"
                             "second:S.cues[1].start})")
        self.assertEqual(r["errs"], [])
        x = r["extra"]
        self.assertEqual(x["after"][0]["start"], 6850)        # uitgelijnd
        self.assertEqual(x["after"][1]["start"], 9161)        # niet gesproken: zoals op schijf, niet +1 s
        self.assertEqual(x["ops"], ["shift"])                 # Ongedaan haalt alleen Overnemen weg
        self.assertEqual(x["second"], 10161)                  # de handmatige +1 s staat er nog

    # ---- sprongen en framerate (blueprint 2026-12-17, aanvulling)
    SHAPE_JOB = {**ALIGN_JOB, "shape": {
        "segments": [], "jumps": [{"at_ms": 1122000, "delta_ms": 185000}], "rate": 1.04268, "rate_reliable": True,
        "rate_cues": 512, "start_offset_ms": 400, "drift_ms": 117600, "fps_from": 25, "fps_to": 23.976,
        "fps_pairs": [[25, 23.976]]}}

    def test_sprong_en_framerate_worden_getoond(self):
        r = self.run_page(
            "setTimeout(()=>document.querySelector('#bAlign').click(),2200);",
            wait=6000, align_job=self.SHAPE_JOB,
            extra="({jumps:[...document.querySelectorAll('#alignJumps .alignJump')].map(e=>e.textContent),"
                  "fps:document.querySelector('#alignFpsTxt').textContent,"
                  "hidden:document.querySelector('#alignFps').className})")
        self.assertEqual(r["errs"], [])
        x = r["extra"]
        self.assertEqual(x["jumps"], ["Sprong gevonden bij 18:42: +3:05"])
        self.assertIn("25 fps gemaakt, video is 23,976 fps", x["fps"])
        self.assertIn("van +0,4 s tot +118 s", x["fps"])
        self.assertNotIn("hide", x["hidden"])

    def test_geen_balk_zonder_framerate_voorstel(self):
        r = self.run_page("setTimeout(()=>document.querySelector('#bAlign').click(),2200);", wait=6000,
                          extra="({hidden:document.querySelector('#alignFps').className,"
                                "jumps:document.querySelectorAll('#alignJumps .alignJump').length})")
        self.assertIn("hide", r["extra"]["hidden"])
        self.assertEqual(r["extra"]["jumps"], 0)

    def test_omzetten_en_opnieuw_uitlijnen_vult_de_lijsten_en_start_een_run(self):
        r = self.run_page(
            "setTimeout(()=>document.querySelector('#bAlign').click(),2200);"
            "setTimeout(()=>{window.__t0=JSON.stringify(S.cues.map(c=>c.start));document.querySelector('#bFpsAlign').click()},5200);",
            wait=8000, align_job=self.SHAPE_JOB,
            extra="({from:document.querySelector('#fpsFrom').value,to:document.querySelector('#fpsTo').value,"
                  "ops:S.ops.map(o=>o.type+(o.factor?':'+o.factor.toFixed(4):'')),"
                  "before:JSON.parse(__t0),after:S.cues.map(c=>c.start)})")
        self.assertEqual(r["errs"], [])
        x = r["extra"]
        self.assertEqual((x["from"], x["to"]), ("25", "23.976"))
        self.assertEqual(x["ops"], [])                             # de omzetting gaat naar de server, niet naar de browsercues
        starts = [b for p, b in self.posts if p == "/api/align/start"]
        self.assertEqual(len(starts), 2)                           # de eerste run en de nieuwe
        # de nieuwe run vraagt de omzetting aan; de server past haar toe op het origineel van schijf
        self.assertNotIn("scale", starts[0])
        self.assertAlmostEqual(starts[1]["scale"], 25 / 23.976, places=4)
        self.assertNotIn("cues", starts[1])

    def test_voorstel_verdwijnt_na_omzetten_en_een_tweede_tik_zet_niet_nog_eens_om(self):
        r = self.run_page(
            "setTimeout(()=>document.querySelector('#bAlign').click(),2200);"
            "setTimeout(()=>{const b=document.querySelector('#bFpsAlign');b.click();b.click();"
            "window.__h=document.querySelector('#alignFps').className},5200);",
            wait=8000, align_job=self.SHAPE_JOB,
            extra="({ops:S.ops.map(o=>o.type),hidden:window.__h})")
        self.assertEqual(r["errs"], [])
        self.assertEqual(len([b for p, b in self.posts if p == "/api/align/start" and "scale" in b]), 1)  # een omzetting, geen twee
        self.assertIn("hide", r["extra"]["hidden"])

    def test_omzetten_gebeurt_niet_als_uitlijnen_niet_mag(self):
        r = self.run_page(
            "setTimeout(()=>document.querySelector('#bAlign').click(),2200);"
            "setTimeout(()=>{S.file='';document.querySelector('#bFpsAlign').click()},5200);",
            wait=7000, align_job=self.SHAPE_JOB, extra="({ops:S.ops.map(o=>o.type)})")
        self.assertEqual(r["extra"]["ops"], [])                    # niets omgezet
        self.assertEqual([p for p, _ in self.posts].count("/api/align/start"), 1)   # and no new run

    def test_sprong_zoeken_menu_keuze_gaat_mee_naar_de_server(self):
        r = self.run_page(
            "setTimeout(()=>{document.querySelector('#tileJump').click();document.querySelector('#bAlign').click()},2200);",
            wait=5000, extra="({shown:document.querySelector('#tileJump').textContent,stored:localStorage.getItem('sync.settings')})")
        self.assertEqual(r["errs"], [])
        self.assertEqual(r["extra"]["shown"], "10 min")                # van de standaard 5 naar 10
        self.assertEqual(json.loads(r["extra"]["stored"])["jump_min"], 10)
        start = [b for p, b in self.posts if p == "/api/align/start"][0]
        self.assertEqual(start["settings"]["jump_search_ms"], 600000)

    def test_uitlijnmethode_standaard_van_de_server_en_keuze_gaat_mee(self):
        r = self.run_page("setTimeout(()=>document.querySelector('#bAlign').click(),1500);", wait=3500,
                          extra="({d:document.querySelector('#tileAlignMethod').textContent})")
        self.assertEqual(r["errs"], [])
        self.assertEqual(r["extra"]["d"], "standaard (per cue)")
        self.assertNotIn("method", [b for p, b in self.posts if p == "/api/align/start"][0]["settings"])
        r = self.run_page(
            "setTimeout(()=>{const t=document.querySelector('#tileAlignMethod');t.click();t.click();"
            "document.querySelector('#bAlign').click()},2200);",
            wait=5000, extra="({d:document.querySelector('#tileAlignMethod').textContent})")
        self.assertEqual(r["extra"]["d"], "hele aflevering")
        self.assertEqual([b for p, b in self.posts if p == "/api/align/start"][0]["settings"]["method"], "global")
        self.run_page("setTimeout(()=>document.querySelector('#bAlign').click(),1500);", wait=3500, query="?alignmethod=global")
        self.assertEqual([b for p, b in self.posts if p == "/api/align/start"][0]["settings"]["method"], "global")

    def test_hele_aflevering_toont_voortgang_zonder_cuetelling(self):
        job = dict(ALIGN_JOB, state="running", percent=42, done=0, global_progress=True,
                   phase="hele aflevering wordt uitgeschreven", rows=[], cues=[])
        r = self.run_page("setTimeout(()=>document.querySelector('#bAlign').click(),1500);", wait=3500, align_job=job,
                          extra="({t:document.querySelector('#alignTxt').textContent,p:document.querySelector('#alignPct').textContent})")
        self.assertEqual(r["errs"], [])
        self.assertIn("hele aflevering wordt uitgeschreven", r["extra"]["t"])
        self.assertNotIn("cues", r["extra"]["t"])
        self.assertEqual(r["extra"]["p"], "42%")

    def test_sprong_zoeken_standaard_5_min_en_url_en_uit(self):
        r = self.run_page("setTimeout(()=>document.querySelector('#bAlign').click(),1500);", wait=3500,
                          extra="({d:document.querySelector('#tileJump').textContent})")
        self.assertEqual(r["extra"]["d"], "5 min")
        start = [b for p, b in self.posts if p == "/api/align/start"][0]
        self.assertEqual(start["settings"]["jump_search_ms"], 300000)
        r = self.run_page("setTimeout(()=>document.querySelector('#bAlign').click(),1500);", wait=3500, query="?jump=0",
                          extra="({d:document.querySelector('#tileJump').textContent})")
        self.assertEqual(r["extra"]["d"], "uit")
        self.assertEqual([b for p, b in self.posts if p == "/api/align/start"][0]["settings"]["jump_search_ms"], 0)
        r = self.run_page("", wait=2000, query="?jump=7", extra="({d:CFG.jump_min})")       # geen keuze: standaard
        self.assertEqual(r["extra"]["d"], 5)

    def test_verwerpen_laat_alles_zoals_het_was(self):
        r = self.run_page(
            "setTimeout(()=>document.querySelector('#bAlign').click(),2200);"
            "setTimeout(()=>document.querySelector('#bDrop').click(),5200);",
            wait=7000, extra="({ops:S.ops.length,res:document.querySelector('#alignRes').className,dirty:S.dirty})")
        self.assertEqual(r["extra"]["ops"], 0)
        self.assertIn("hide", r["extra"]["res"])

    def test_opslaan_ververst_de_speler(self):
        r = self.run_page(
            "setTimeout(()=>{document.querySelector('button[data-d=\"1000\"]').click();"
            "document.querySelector('#bSave').click()},2500);",
            wait=6000, extra="({toast:document.querySelector('#toast').textContent})")
        self.assertEqual(r["errs"], [])
        refresh = [b for p, b in self.posts if p == "/api/player/refresh"]
        self.assertEqual(len(refresh), 1)
        self.assertEqual((refresh[0]["kind"], refresh[0]["saved_path"], refresh[0]["method"], refresh[0]["item_id"]),
                         ("srt", SYNCED, "auto", "item-1"))
        self.assertIn("SYNCED opgeslagen · tv herladen", r["extra"]["toast"])

    SAVE = ("setTimeout(()=>{document.querySelector('button[data-d=\"1000\"]').click();"
            "document.querySelector('#bSave').click()},2500);")

    TOAST = "({toast:document.querySelector('#toast').textContent,cls:document.querySelector('#toast').className})"

    def bodies(self, route):
        return [b for p, b in self.posts if p == route]

    def test_opslaan_schrijft_synced_herlaadt_een_keer_en_zegt_wanneer_de_mkv_volgt(self):
        r = self.run_page(self.SAVE, wait=8000,
                          extra="({toast:document.querySelector('#toast').textContent,sub:S.subPath,"
                                "sel:document.querySelector('#subSel').value,ops:S.ops.length,"
                                "btn:document.querySelector('#bSave').textContent,"
                                "dis:document.querySelector('#bSave').disabled})")
        self.assertEqual(r["errs"], [])
        paths = [p for p, _ in self.posts]
        self.assertEqual(paths.count("/api/sync/save"), 1)
        self.assertNotIn("/api/mkv/save", paths)
        self.assertNotIn("/api/subtitle/save", paths)
        save = self.bodies("/api/sync/save")[0]
        self.assertEqual((save["video_path"], save["source"], save["embed"]), (VIDEO, {"srt_path": SRT}, True))
        self.assertNotIn("confirm", save)
        self.assertNotIn("language", save)
        refresh = self.bodies("/api/player/refresh")
        self.assertEqual([(b["kind"], b["saved_path"]) for b in refresh], [("srt", SYNCED)])
        x = r["extra"]
        self.assertEqual((x["sub"], x["sel"], x["ops"], x["btn"], x["dis"]), (SYNCED, SYNCED, 0, "Opslaan", True))
        self.assertEqual(x["toast"], "SYNCED opgeslagen · tv herladen · in de MKV na het kijken")

    def test_inbedden_uit_in_het_menu_gaat_mee_als_embed_false(self):
        r = self.run_page(self.SAVE, wait=6000, query="?embed=0", embed={"skipped": "off"}, extra=self.TOAST)
        self.assertFalse(self.bodies("/api/sync/save")[0]["embed"])
        self.assertIn("inbedden staat uit", r["extra"]["toast"])

    def test_twee_sporen_en_een_wachtrijfout_worden_gezegd(self):
        r = self.run_page(self.SAVE, wait=6000, embed={"skipped": "two_tracks", "tracks": [3, 5]}, extra=self.TOAST)
        self.assertIn("twee Engels sporen (3, 5)", r["extra"]["toast"])
        r = self.run_page(self.SAVE, wait=6000, embed={"error": "de wachtrij kon niet geschreven worden"},
                          extra=self.TOAST)
        self.assertIn("niet in de MKV: de wachtrij", r["extra"]["toast"])
        self.assertIn("err", r["extra"]["cls"])

    def test_speler_bijwerken_uit_laat_de_speler_met_rust_maar_jellyfin_wordt_wel_ververst(self):
        self.run_page(
            "setTimeout(()=>{document.querySelector('button[data-d=\"1000\"]').click();"
            "document.querySelector('#bSave').click()},2500);", wait=6000, query="?refresh=0")
        self.assertIn("/api/sync/save", [p for p, _ in self.posts])
        self.assertNotIn("/api/player/refresh", [p for p, _ in self.posts])
        self.assertIn("/api/item/refresh", [p for p, _ in self.posts])

    def test_opslaan_ververst_eerst_het_item_met_de_opgeslagen_tijden(self):
        self.run_page(self.SAVE, wait=6000)
        paths = [p for p, _ in self.posts]
        self.assertLess(paths.index("/api/item/refresh"), paths.index("/api/player/refresh"))
        body = [b for p, b in self.posts if p == "/api/item/refresh"][0]
        self.assertEqual((body["kind"], body["saved_path"], body["video_path"]), ("srt", SYNCED, VIDEO))
        # de tijden van wat op schijf staat: de cues na de +1 s-verschuiving
        self.assertEqual(len(body["expect"]), len(CUES))
        self.assertEqual(body["expect"][0][0], round(CUES[0]["start"]) + 1000)

    def test_jellyfin_toont_de_oude_tijden_dan_zegt_de_pagina_het_en_blijft_de_speler_met_rust(self):
        r = self.run_page(self.SAVE, wait=6000,
                          item_answer={"ok": False, "reason": "stale", "waited_s": 75,
                                       "message": "Jellyfin geeft nog de oude tijden na 75 s"},
                          extra="({toast:document.querySelector('#toast').textContent,cls:document.querySelector('#toast').className})")
        self.assertIn("nog niet", r["extra"]["toast"])
        self.assertIn("oude tijden", r["extra"]["toast"])
        self.assertIn("err", r["extra"]["cls"])
        self.assertNotIn("/api/player/refresh", [p for p, _ in self.posts])

    def test_gestopt_toont_hervatten_en_niet_gezien_wordt_rood(self):
        r = self.run_page(
            "setTimeout(()=>{document.querySelector('button[data-d=\"1000\"]').click();"
            "document.querySelector('#bSave').click()},2500);", wait=6000,
            refresh_answer={"ok": True, "method_used": "stop-resume", "verified": False, "position_ms": 1421000},
            extra="({toast:document.querySelector('#toast').textContent,cls:document.querySelector('#toast').className})")
        self.assertIn("Gestopt op 23:41", r["extra"]["toast"])
        self.assertIn("Hervatten", r["extra"]["toast"])
        self.assertIn("err", r["extra"]["cls"])
        r = self.run_page(
            "setTimeout(()=>{document.querySelector('button[data-d=\"1000\"]').click();"
            "document.querySelector('#bSave').click()},2500);", wait=6000,
            refresh_answer={"ok": False, "reason": "not_seen", "message": "x"},
            extra="({toast:document.querySelector('#toast').textContent})")
        self.assertIn("Jellyfin zag hem niet", r["extra"]["toast"])

    def test_uitlijnen_knop_zegt_waarom_hij_grijs_is(self):
        # De enige srt in de mock is Engels; zet de taal op Nederlands en de knop moet dat zeggen.
        r = self.run_page(
            "setTimeout(()=>{S.subMeta={...S.subMeta,language:'nld'};},2200);", wait=4000,
            extra="({dis:document.querySelector('#bAlign').disabled,hint:document.querySelector('#alignHint').textContent})")
        self.assertTrue(r["extra"]["dis"])
        self.assertEqual(r["extra"]["hint"], "uitlijnen: alleen Engels")

    # ---- SYNC

    NUDGE = "document.querySelector('button[data-d=\"1000\"]').click();"
    PICK = ("{const s=document.querySelector('#subSel');s.value=%s;s.dispatchEvent(new Event('change'));}")

    def test_bij_een_losse_srt_maakt_alleen_de_eerste_wijziging_sync(self):
        r = self.run_page(
            "setTimeout(()=>{%s},2500);setTimeout(()=>{%s undo();"
            "document.querySelector('#bReset').click();document.querySelector('#bFps').click();},3500);"
            % (self.NUDGE, self.NUDGE), wait=5000)
        self.assertEqual(r["errs"], [])
        self.assertEqual([p for p, _ in self.posts], ["/api/sync/begin"])
        self.assertEqual(self.bodies("/api/sync/begin")[0], {"video_path": VIDEO, "source": {"srt_path": SRT}})

    def test_alleen_laden_maakt_niets(self):
        self.run_page("", wait=4000)
        self.assertEqual(self.posts, [])

    def test_na_het_uithalen_precies_een_begin(self):
        self.run_page("setTimeout(()=>%s,2500);setTimeout(()=>{%s%s},4000);"
                      % (self.PICK % "'emb:2'", self.NUDGE, self.NUDGE), wait=6000)
        self.assertEqual(self.bodies("/api/sync/begin"), [{"video_path": VIDEO, "source": {"track_id": 2}}])

    # ---- the line under Save, and the button

    LINE = "({line:document.querySelector('#saveLine').textContent,btn:document.querySelector('#bSave').textContent})"

    def test_de_regel_zegt_vooraf_wat_opslaan_doet(self):
        def line(tracks, query="", script=""):
            r = self.run_page(script or "setTimeout(()=>{%s},2500);" % self.NUDGE, wait=4500, query=query,
                              tracks={**TRACKS, "tracks": tracks}, extra=self.LINE)
            return r["extra"]
        x = line([track(3)])
        self.assertEqual(x["line"], "Opslaan schrijft: Serie S01E01.SYNCED.en.srt · daarna in de MKV, "
                                    "vervangt spoor 3 'English'")
        self.assertEqual(x["btn"], "Opslaan · +1,0 s")
        self.assertIn("als nieuw spoor", line([])["line"])
        self.assertIn("niet in de MKV: twee Engels sporen (3, 5)", line([track(3), track(5)])["line"])
        self.assertIn("inbedden staat uit", line([track(3)], query="?embed=0")["line"])

    def test_een_srt_zonder_taal_vraagt_eerst_een_taal(self):
        bare = "/media/demo/Serie S01E01.srt"
        r = self.run_page(
            "setTimeout(()=>{%s},2500);setTimeout(()=>{window.__a=[document.querySelector('#bSave').textContent,"
            "document.querySelector('#bSave').disabled,document.querySelector('#mkvBar').className];"
            "document.querySelector('#langLine').click();document.querySelector('#langTilesMain button').click();},3500);"
            % self.NUDGE, wait=6000,
            subs=[entry(bare, "original", key=None, synced_name=None, language=None, display="Onbekend")],
            tracks={**TRACKS, "lang_buttons": [{"code": "eng", "display": "Engels"}]},
            extra="({before:__a,after:document.querySelector('#bSave').textContent})")
        self.assertEqual(r["errs"], [])
        self.assertEqual(r["extra"]["before"][:2], ["kies eerst een taal", True])
        self.assertNotIn("hide", r["extra"]["before"][2])
        self.assertEqual(r["extra"]["after"], "Opslaan · +1,0 s")
        # begin only once the language is known, and with that language
        self.assertEqual(self.bodies("/api/sync/begin"),
                         [{"video_path": VIDEO, "source": {"srt_path": bare}, "language": "eng"}])

    # ---- ASS/SSA

    ASS = {**TRACKS, "tracks": [track(3, codec="SubStationAlpha", ass=True, editable="convert")]}
    TAP = "document.querySelector('#bSave').click();window.__t.push(document.querySelector('#bSave').textContent);"

    def test_ass_vraagt_drie_tikken(self):
        r = self.run_page(
            "window.__t=[];setTimeout(()=>{%s %s},2500);setTimeout(()=>{window.__n=0;%s},3000);"
            "setTimeout(()=>{%s},3500);" % (self.NUDGE, self.TAP, self.TAP, self.TAP),
            wait=6000, tracks=self.ASS, extra="__t")
        self.assertEqual(r["errs"], [])
        self.assertEqual(r["extra"][:2], ["ASS-opmaak gaat verloren in de MKV — tik nog eens", "Zeker? tik nog eens"])
        self.assertEqual([b.get("confirm") for b in self.bodies("/api/sync/save")], ["ass_loss"])

    def test_twee_tikken_bij_ass_slaan_niets_op_en_vallen_na_tien_seconden_terug(self):
        r = self.run_page(
            "window.__t=[];setTimeout(()=>{%s %s %s},2500);" % (self.NUDGE, self.TAP, self.TAP),
            wait=15000, tracks=self.ASS, extra="({t:__t,now:document.querySelector('#bSave').textContent})")
        self.assertEqual(self.bodies("/api/sync/save"), [])
        self.assertEqual(r["extra"]["now"], "Opslaan · +1,0 s")

    def test_weigert_de_server_om_ass_dan_begint_de_reeks_opnieuw(self):
        # the page does not know (the track list says nothing about ASS), the server does
        r = self.run_page(
            "window.__t=[];setTimeout(()=>{%s document.querySelector('#bSave').click()},2500);"
            "setTimeout(()=>{window.__t.push(document.querySelector('#bSave').textContent);%s %s},3500);"
            % (self.NUDGE, self.TAP, self.TAP), wait=6000, ass_refusals=1, extra="__t")
        self.assertEqual(r["extra"][0], "ASS-opmaak gaat verloren in de MKV — tik nog eens")
        self.assertEqual([b.get("confirm") for b in self.bodies("/api/sync/save")], [None, "ass_loss"])

    # ---- the list

    def test_de_lijst_noemt_rol_en_status_en_kiest_synced(self):
        subs = [entry(SYNC, "sync"), entry(SRT, "original"), entry(SYNCED, "synced", embed_status="in_mkv")]
        r = self.run_page("", subs=subs, tracks={**TRACKS, "tracks": [track(7, own=True)]},
                          extra="({sel:S.subPath,opts:[...document.querySelectorAll('#subSel option')]"
                                ".map(o=>o.textContent),dis:document.querySelector('#bSave').disabled})")
        self.assertEqual(r["errs"], [])
        x = r["extra"]
        self.assertEqual(x["sel"], SYNCED)
        self.assertEqual(x["opts"], ["-", "Engels · origineel", "Engels · SYNC — kopie van het origineel",
                                     "Engels · SYNCED — in de MKV", "[7] Engels · SYNCED · SubRip/SRT (ingebed)"])
        self.assertTrue(x["dis"])                              # already in the MKV

    def test_sync_wordt_nooit_vanzelf_gekozen(self):
        r = self.run_page("", subs=[entry(SYNC, "sync")], extra="S.subPath")
        self.assertIsNone(r["extra"])

    def test_een_mislukt_inbedden_kan_opnieuw_zonder_wijziging(self):
        subs = [entry(SYNCED, "synced", embed_status="failed", embed_error="geen ruimte")]
        r = self.run_page("setTimeout(()=>document.querySelector('#bSave').click(),2500);", wait=5000, subs=subs,
                          extra="document.querySelector('#subSel').options[1].textContent")
        self.assertIn("niet in de MKV (geen ruimte)", r["extra"])
        self.assertEqual(len(self.bodies("/api/sync/save")), 1)

    # ---- the queue strip

    QUEUE = "[...document.querySelectorAll('#queue .qrow')].map(e=>[e.className,e.textContent])"

    def test_de_strook_toont_wachten_en_annuleren_vraagt_twee_tikken(self):
        b = "document.querySelector('#queue button').click();"
        r = self.run_page(
            "setTimeout(()=>{window.__a=%s;%s window.__b=document.querySelector('#queue button').textContent;},2000);"
            % (self.QUEUE, b), wait=4000, pending=[[queued()]], extra="({a:__a,b:__b})")
        self.assertEqual(r["errs"], [])
        self.assertEqual(r["extra"]["a"], [["qrow waiting",
                         "S01E01 — SYNCED opgeslagen · wacht tot TV stoptNiet inbedden"]])
        self.assertEqual(r["extra"]["b"], "Zeker niet?")
        self.assertEqual(self.bodies("/api/pending/cancel"), [])
        self.run_page("setTimeout(()=>{%s %s},2000);" % (b, b), wait=4000, pending=[[queued()]])
        self.assertEqual(self.bodies("/api/pending/cancel"), [{"id": "a" * 16}])

    def test_kort_na_opslaan_zegt_de_strook_op_wie_gewacht_wordt(self):
        r = self.run_page(self.SAVE, wait=8000, pending=[[], [queued(waiting_reason=None)], [queued()]],
                          extra=self.QUEUE)
        self.assertIn("wacht tot TV stopt", r["extra"][0][1])

    def test_klaar_is_groen_met_melding_en_ok_blijft_onthouden(self):
        done = [queued("done")]
        r = self.run_page(
            "setTimeout(()=>{window.__a=%s;window.__toast=document.querySelector('#toast').textContent;"
            "document.querySelector('#queue button').click();window.__n=document.querySelectorAll('#queue .qrow').length;"
            "window.__seen=localStorage.getItem('sync.seenDone')},9000);" % self.QUEUE,
            wait=11000, pending=[[queued("running", percent=42)], done],
            extra="({a:__a,toast:__toast,n:__n,seen:__seen})")
        self.assertEqual(r["errs"], [])
        x = r["extra"]
        self.assertEqual(x["a"][0][0], "qrow done")
        self.assertRegex(x["a"][0][1], r"^S01E01 — Klaar \d\d:\d\d · SYNCED zit in de MKV als 'English SYNCED'OK$")
        self.assertEqual(x["toast"], "S01E01: SYNCED zit nu in de MKV")
        self.assertEqual((x["n"], json.loads(x["seen"])), (0, ["a" * 16 + ":1800000000"]))

    def test_de_andere_teksten_van_de_strook(self):
        items = [queued(waiting_reason=None, eta_s=45), queued("failed", id="b" * 16, error="geen ruimte"),
                 queued("done", id="c" * 16, verified=False), queued("cancelled", id="d" * 16),
                 queued("running", id="e" * 16, percent=42)]
        r = self.run_page("", pending=[items], extra=self.QUEUE)
        texts = [t for _, t in r["extra"]]
        self.assertEqual(len(texts), 4)
        self.assertIn("in de MKV over 1 min", texts[0])
        self.assertIn("Niet in de MKV gezet: geen ruimte", texts[1])
        self.assertIn("in de MKV, Jellyfin nog niet bijgewerkt", texts[2])
        self.assertIn("In de MKV zetten… 42 %", texts[3])

    # ---- unsaved work

    BAR = ("({bar:document.querySelector('#unsavedBar').className,txt:document.querySelector('#unsavedTxt').textContent,"
           "ops:S.ops.length,sub:S.subPath,mode:S.mode,toast:document.querySelector('#toast').textContent,"
           "first:S.cues.length?S.cues[0].start:null,stored:localStorage.getItem('sync.unsaved')})")

    def test_wisselen_van_bestand_toont_de_balk_en_terug_zet_de_wijzigingen_terug(self):
        subs = [entry(SRT, "original"), entry(SYNC, "sync")]
        r = self.run_page(
            "setTimeout(()=>%s,2200);setTimeout(()=>{%s},3000);"
            "setTimeout(()=>{window.__own=document.querySelector('#unsavedBar').className;%s},3500);"
            "setTimeout(()=>{window.__away=[document.querySelector('#unsavedTxt').textContent,S.ops.length];"
            "document.querySelector('#bUnsavedBack').click()},4500);"
            % (self.PICK % json.dumps(SRT), self.NUDGE, self.PICK % json.dumps(SYNC)),
            wait=7000, subs=subs, extra="({...%s,own:__own,away:__away})" % self.BAR)
        self.assertEqual(r["errs"], [])
        x = r["extra"]
        self.assertIn("hide", x["own"])                       # the opened file itself: no bar
        self.assertEqual(x["away"], ["Niet opgeslagen: S01E01 · +1,0 s", 0])
        self.assertEqual((x["sub"], x["ops"], x["first"]), (SRT, 1, CUES[0]["start"] + 1000))
        self.assertIn("hide", x["bar"])
        self.assertEqual([p for p, _ in self.posts].count("/api/sync/save"), 0)

    def unsaved(self, **extra):
        v = {"name": "S01E01", "video": VIDEO, "opened": {"kind": "srt", "path": SRT}, "key": "eng|0|0",
             "lang": None, "fingerprint": "%d:%d:%d" % (len(CUES), CUES[0]["start"], CUES[-1]["start"]),
             "ops": [{"type": "shift", "from": 0, "delta": 500}], "offset": "+0,5 s", **extra}
        return "localStorage.setItem('sync.unsaved',JSON.stringify({...%s,at:Date.now()}));loadUnsaved();" % json.dumps(v)

    def test_na_herladen_opent_terug_het_bestand_ook_vanaf_de_tv_in_lokale_modus(self):
        other = "/media/demo/Ander.mkv"
        r = self.run_page(
            self.unsaved() + "setTimeout(()=>{S.file=%s;document.querySelector('#bUnsavedBack').click()},2500);"
            % json.dumps(other), wait=6000, extra=self.BAR)
        self.assertEqual(r["errs"], [])
        x = r["extra"]
        self.assertEqual((x["mode"], x["sub"], x["ops"], x["first"]), ("local", SRT, 1, CUES[0]["start"] + 500))

    def test_een_veranderd_bestand_krijgt_de_wijzigingen_niet(self):
        r = self.run_page(self.unsaved(fingerprint="9:9:9") +
                          "setTimeout(()=>document.querySelector('#bUnsavedBack').click(),2500);",
                          wait=5000, extra=self.BAR)
        self.assertEqual(r["extra"]["ops"], 0)
        self.assertIn("intussen veranderd", r["extra"]["toast"])
        self.assertIsNotNone(r["extra"]["stored"])

    def test_weggooien_en_verlopen_werk(self):
        r = self.run_page(self.unsaved() + "setTimeout(()=>document.querySelector('#bUnsavedDrop').click(),2500);",
                          extra=self.BAR)
        self.assertEqual((r["extra"]["stored"], "hide" in r["extra"]["bar"]), (None, True))
        r = self.run_page(self.unsaved() + "const v=JSON.parse(localStorage.getItem('sync.unsaved'));"
                          "[].concat(v).forEach(u=>u.at-=8*86400e3);localStorage.setItem('sync.unsaved',JSON.stringify(v));loadUnsaved();",
                          extra=self.BAR)
        self.assertEqual((r["extra"]["stored"], "hide" in r["extra"]["bar"]), (None, True))

    # ---- keuring 1
    def test_voor_nul_wordt_geklemd_en_gezegd(self):
        back = "document.querySelector('button[data-d=\"-1000\"]').click();"
        r = self.run_page("setTimeout(()=>{%s%s},2500);" % (back, back),
                          extra="({c:S.cues.map(c=>[c.start,c.end]),toast:document.querySelector('#toast').textContent})")
        self.assertEqual(r["extra"]["c"][0], [0, 1000])              # 1000-3000 shifted by -2000
        self.assertIn("vóór 0:00", r["extra"]["toast"])
        r = self.run_page("setTimeout(()=>{S.ops.push({type:'shift',from:0,delta:-6000});applyOps();"
                          "S.ops.push({type:'shift',from:0,delta:6000});applyOps();},2500);",
                          extra="S.cues.map(c=>[c.start,c.end])")
        self.assertEqual(r["extra"][0], [1000, 3000])                # shifting back gives the old times

    def test_na_een_mislukte_mux_zonder_tv_sessie_kan_opslaan_opnieuw(self):
        r = self.run_page(self.SAVE, wait=7000, idle="failed",
                          extra="({status:S.subMeta.embed_status,grey:document.querySelector('#bSave').disabled})")
        self.assertEqual(r["extra"], {"status": "failed", "grey": False})

    def test_ongedaan_tijdens_het_opslaan_verliest_geen_stap(self):
        undo = "undo();"
        r = self.run_page("setTimeout(()=>{%sdocument.querySelector('#bSave').click();%s%s},2500);"
                          % (self.NUDGE, undo, self.NUDGE), wait=6000,
                          extra="({ops:S.ops.length,first:S.cues[0].start})")
        self.assertEqual(r["extra"], {"ops": 1, "first": CUES[0]["start"] + 2000})

    STORED = "JSON.parse(localStorage.getItem('sync.unsaved')||'[]')"

    def test_niet_opgeslagen_werk_per_bestand(self):
        subs = [entry(SRT, "original"), entry(SYNC, "sync")]
        r = self.run_page(
            "setTimeout(()=>%s,2200);setTimeout(()=>{%s},3000);setTimeout(()=>%s,3500);setTimeout(()=>{%s},4500);"
            "setTimeout(()=>%s,5000);" % (self.PICK % json.dumps(SRT), self.NUDGE, self.PICK % json.dumps(SYNC),
                                         self.NUDGE, self.PICK % json.dumps(SRT)),
            wait=7000, subs=subs,
            extra="({files:%s.map(u=>u.opened.path),txt:document.querySelector('#unsavedTxt').textContent})" % self.STORED)
        self.assertEqual(r["extra"]["files"], [SRT, SYNC])
        self.assertIn("(+1)", r["extra"]["txt"])

    def test_het_elfde_bestand_duwt_het_oudste_weg_en_zegt_dat(self):
        many = ("localStorage.setItem('sync.unsaved',JSON.stringify([...Array(10).keys()].map(n=>({name:'E'+n,"
                "video:'/media/demo/v'+n+'.mkv',opened:{kind:'srt',path:'p'+n},ops:[],at:Date.now()}))));loadUnsaved();")
        r = self.run_page(many + "setTimeout(()=>{%s},2500);" % self.NUDGE,
                          extra="({n:%s.length,first:%s[0].name,toast:document.querySelector('#toast').textContent})"
                          % (self.STORED, self.STORED))
        self.assertEqual((r["extra"]["n"], r["extra"]["first"]), (10, "E1"))
        self.assertIn("E0 is vervallen", r["extra"]["toast"])

    def test_verlopen_werk_wordt_gemeld(self):
        r = self.run_page(self.unsaved() + "const v=JSON.parse(localStorage.getItem('sync.unsaved'));"
                          "[].concat(v).forEach(u=>u.at-=8*86400e3);localStorage.setItem('sync.unsaved',JSON.stringify(v));"
                          "loadUnsaved();window.__said=document.querySelector('#toast').textContent;", extra="__said")
        self.assertIn("is gewist: S01E01", r["extra"])

    def test_taalkeuze_alleen_als_de_taal_onbekend_is(self):
        pick = "setTimeout(()=>{%s},2500);" % (self.PICK % json.dumps("emb:2"))
        bar = "document.querySelector('#mkvBar').classList.contains('hide')"
        self.assertTrue(self.run_page("", extra=bar)["extra"])                       # loose srt with a language
        self.assertTrue(self.run_page(pick, wait=6000, extra=bar)["extra"])          # track with a language
        bare = {**TRACKS, "tracks": [{**TRACKS["tracks"][0], "language": None, "language_display": "Onbekend",
                                      "key": None, "synced_name": None}]}
        self.assertFalse(self.run_page(pick, wait=6000, tracks=bare, extra=bar)["extra"])

    def test_onbekend_is_geen_taal_voor_opslaan(self):
        r = self.run_page("setTimeout(()=>{S.langMore=[{code:'fra',display:'Frans'},{code:'und',display:'Onbekend'}];"
                          "S.langButtons=[];renderLangTiles()},2500);",
                          extra="document.querySelector('#langTilesOther').textContent")
        self.assertIn("Frans", r["extra"])
        self.assertNotIn("Onbekend", r["extra"])

    # ---- keuring 2
    def test_stappen_na_het_versturen_blijven_als_niet_opgeslagen_werk(self):
        # save, one more step before the answer is in, then another file
        subs = [entry(SRT, "original"), entry(SYNC, "sync")]
        r = self.run_page(
            "setTimeout(()=>{%sdocument.querySelector('#bSave').click();%s%s},2500);"
            % (self.NUDGE, self.NUDGE, self.PICK % json.dumps(SYNC)),
            wait=7000, subs=subs + [entry(SYNCED, "synced")],
            extra="%s.map(u=>[u.opened.path,u.ops.length])" % self.STORED, query="")
        self.assertEqual(r["extra"], [[SYNCED, 1]])

    def test_synced_van_een_vorige_versie_opent_niet_vanzelf(self):
        subs = [entry(SRT, "original"), entry(SYNCED, "synced", stale=True)]
        r = self.run_page(subs=subs, extra="({sub:S.subPath,list:document.querySelector('#subSel').textContent})")
        self.assertEqual(r["extra"]["sub"], SRT)
        self.assertIn("hoort bij een vorige versie", r["extra"]["list"])

    def test_opslaan_van_een_oud_bestand_vraagt_een_tweede_tik(self):
        subs = [entry(SRT, "original"), entry(SYNCED, "synced", stale=True)]
        tap = "document.querySelector('#bSave').click();"
        r = self.run_page(
            "setTimeout(()=>%s,2200);setTimeout(()=>{%s%s;window.__b=document.querySelector('#bSave').textContent},3200);"
            "setTimeout(()=>{%s},4200);" % (self.PICK % json.dumps(SYNCED), self.NUDGE, tap, tap),
            wait=7000, subs=subs, extra="__b")
        self.assertIn("vorige versie", r["extra"])
        self.assertEqual([b.get("stale_ok") for b in self.bodies("/api/sync/save")], [True])

    # ---- the server knows the file is old, the list does not say so (yet)
    BUTTON = "window.__t.push(document.querySelector('#bSave').textContent);"

    def test_a_refusal_for_an_old_file_is_confirmed_by_the_next_tap(self):
        tap = "document.querySelector('#bSave').click();"
        r = self.run_page(
            "window.__t=[];setTimeout(()=>{%s%s},2500);setTimeout(()=>{%s%s},3500);"
            "setTimeout(()=>{%s%s},4500);" % (self.NUDGE, tap, self.BUTTON, tap, self.NUDGE, tap),
            wait=7000, stale_refusals=1, extra="__t")
        self.assertEqual(r["errs"], [])
        self.assertIn("vorige versie", r["extra"][0])
        # refused, confirmed, and the confirmation is not carried into the save after that
        self.assertEqual([b.get("stale_ok") for b in self.bodies("/api/sync/save")], [None, True, None])

    def test_the_confirmation_does_not_follow_to_another_file(self):
        tap = "document.querySelector('#bSave').click();"
        r = self.run_page(
            "setTimeout(()=>{%s%s},2500);setTimeout(()=>%s,3500);setTimeout(()=>{%s%s},4500);"
            % (self.NUDGE, tap, self.PICK % json.dumps(SYNC), self.NUDGE, tap),
            wait=7000, stale_refusals=1, subs=[entry(SRT, "original"), entry(SYNC, "sync")])
        self.assertEqual(r["errs"], [])
        self.assertEqual([b.get("stale_ok") for b in self.bodies("/api/sync/save")], [None, None])

    def test_a_refusal_that_arrives_after_leaving_the_file_asks_nothing_of_the_next(self):
        tap = "document.querySelector('#bSave').click();"
        r = self.run_page(
            "window.__t=[];setTimeout(()=>{%s%s%s},2500);setTimeout(()=>{%s%s},4500);"
            % (self.NUDGE, tap, self.PICK % json.dumps(SYNC), self.NUDGE, self.BUTTON + tap),
            wait=7000, stale_refusals=1, subs=[entry(SRT, "original"), entry(SYNC, "sync")], extra="__t")
        self.assertEqual(r["errs"], [])
        self.assertNotIn("vorige versie", r["extra"][0])
        self.assertEqual([b.get("stale_ok") for b in self.bodies("/api/sync/save")], [None, None])

    def test_a_step_during_saving_is_not_work_of_an_earlier_visit(self):
        # Save, and 0,1 s more before the answer is in; the same file stays open.
        r = self.run_page(
            "window.__said=[];const real=toast;toast=(m,...a)=>{__said.push(m);real(m,...a)};"
            "setTimeout(()=>{%sdocument.querySelector('#bSave').click();"
            "document.querySelector('button[data-d=\\\"100\\\"]').click()},2500);" % self.NUDGE,
            wait=7000, extra="({said:__said,kept:%s.map(u=>[u.opened.path,u.ops.length]),ops:S.ops.length})" % self.STORED)
        self.assertEqual(r["errs"], [])
        x = r["extra"]
        self.assertEqual([m for m in x["said"] if "is vervangen" in m], [])
        self.assertEqual((x["kept"], x["ops"]), ([[SYNCED, 1]], 1))


if __name__ == "__main__":
    unittest.main()

