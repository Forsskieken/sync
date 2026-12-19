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
import http.server
import json
import re
import shutil
import subprocess
import threading
import unittest
from pathlib import Path

HTML = Path(__file__).resolve().parent.parent / "sync.html"
CHROMIUM = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")

VIDEO = "/media/demo/Serie S01E01.mkv"
SRT = "/media/demo/Serie S01E01.- 1x01 - Pilot.en.srt"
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
                   "forced": False, "hearing_impaired": False, "tag": ".en"}],
}
TRACKS = {
    "path": VIDEO, "size": 1000, "lang_buttons": [], "lang_more": [],
    "tracks": [{"id": 2, "type": "subtitles", "codec": "SubRip/SRT", "language": "rum",
                "language_display": "Roemeens", "editable": True, "default": True,
                "forced": False, "hearing_impaired": False, "name": None}],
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
            if p in ("/", "/sync.html"):
                self._send(self.server.page, "text/html; charset=utf-8")
            elif p == "/api/session":
                self._send(session)
            elif p == "/api/subtitle":
                self._send({"path": SRT, "name": Path(SRT).name, "cues": CUES})
            elif p == "/api/mkv/tracks":
                self._send(TRACKS)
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
            elif p == "/api/subtitle/save":
                answer = {"saved": SRT, "backup": SRT + ".orig", "cues": len(CUES)}
                if self.server.embed:
                    answer["embed"] = self.server.embed
                self._send(answer)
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


@unittest.skipUnless(CHROMIUM, "chromium niet gevonden")
class SyncHtml(unittest.TestCase):
    def run_page(self, script="", wait=4000, query="", extra="null", refresh_answer=None, align_job=None, embed=None, item_answer=None):
        probe = (PROBE.replace("%s", extra).replace("@@SCRIPT@@", script).replace("@@WAIT@@", str(wait)))
        page = HTML.read_text(encoding="utf-8").replace("</body>", probe + "</body>")
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _handler(SESSION))
        srv.page = page.encode()
        srv.posts = []
        srv.align_job = align_job or ALIGN_JOB
        srv.embed = embed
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
            "window.__ops=S.ops.length;document.querySelector('#bUndo').click();},5200);",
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
        self.assertNotIn("/api/subtitle/save", paths)
        start = [b for p, b in self.posts if p == "/api/align/start"][0]
        self.assertEqual((start["lang"], start["path"]), ("eng", VIDEO))
        self.assertEqual(start["settings"]["window_ms"], 25000)
        self.assertEqual(start["settings"]["fast_gap"], 700)
        # the server reads the cues from disk: the page names the srt and sends no cues
        self.assertEqual(start["sub_path"], SRT)
        self.assertNotIn("cues", start)
        self.assertNotIn("track_id", start)

    def test_geen_uitlegnotitie_onder_de_uitlijnknop(self):
        # Die tekst is niet nodig: er wordt altijd uitgelijnd op de gekozen ondertitel erboven.
        r = self.run_page("setTimeout(()=>document.querySelector('#bAlign').click(),2200);", wait=4500,
                          extra="({n:document.querySelectorAll('#alignOrigNote').length,"
                                "txt:document.querySelector('#alignBar').textContent})")
        self.assertEqual(r["errs"], [])
        self.assertEqual(r["extra"]["n"], 0)
        self.assertNotIn("origineel op schijf", r["extra"]["txt"])

    def test_knoppen_en_cuelijst_staan_direct_onder_de_framerate_balk(self):
        # Volgorde in de pagina: framerate, dan Ongedaan/Herstel/Herladen/Opslaan, dan de cuelijst.
        r = self.run_page("", wait=2500, extra="(()=>{const o=[...document.body.querySelectorAll("
                          "'#fpsBox,#bUndo,#bReset,#bReload,#bSave,#cueList')].map(e=>e.id);"
                          "const nxt=document.querySelector('#fpsBox').nextElementSibling;"
                          "return {o, between:[...document.querySelectorAll('body > *')].map(e=>e.id||e.className||e.tagName)"
                          ".join('|')}})()")
        self.assertEqual(r["errs"], [])
        self.assertEqual(r["extra"]["o"], ["fpsBox", "bUndo", "bReset", "bReload", "bSave", "cueList"])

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
            "setTimeout(()=>document.querySelector('#bUndo').click(),5600);",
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
            "setTimeout(()=>{S.videoPath='';document.querySelector('#bFpsAlign').click()},5200);",
            wait=7000, align_job=self.SHAPE_JOB, extra="({ops:S.ops.map(o=>o.type)})")
        self.assertEqual(r["extra"]["ops"], [])                    # niets omgezet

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
                         ("srt", SRT, "auto", "item-1"))
        self.assertIn("Ondertitel ververst", r["extra"]["toast"])
        self.assertIn("opnieuw gestart op", r["extra"]["toast"])

    SAVE = ("setTimeout(()=>{document.querySelector('button[data-d=\"1000\"]').click();"
            "document.querySelector('#bSave').click()},2500);")

    def test_opslaan_vraagt_inbedden_en_herlaadt_pas_als_dat_klaar_is(self):
        r = self.run_page(self.SAVE, wait=8000, embed={"job": "e1"},
                          extra="({toast:document.querySelector('#toast').textContent,"
                                "mux:document.querySelector('#muxTxt').textContent})")
        self.assertEqual(r["errs"], [])
        save = [b for p, b in self.posts if p == "/api/subtitle/save"][0]
        self.assertEqual(save["video_path"], VIDEO)
        refresh = [b for p, b in self.posts if p == "/api/player/refresh"]
        self.assertEqual(len(refresh), 1)                   # een keer, na het inbedden
        self.assertEqual((refresh[0]["kind"], refresh[0]["saved_path"]), ("mkv", VIDEO))
        self.assertEqual(r["extra"]["mux"], "ingebed")

    def test_inbedden_uit_in_het_menu_stuurt_geen_video_mee(self):
        self.run_page(self.SAVE, wait=6000, query="?embed=0")
        save = [b for p, b in self.posts if p == "/api/subtitle/save"][0]
        self.assertIsNone(save["video_path"])

    def test_inbedden_geweigerd_toont_de_reden_en_herlaadt_de_srt(self):
        r = self.run_page(self.SAVE, wait=6000, embed={"error": "Opgeslagen als srt, maar niet ingebed: er loopt al een taak"},
                          extra="({toast:document.querySelector('#toast').textContent})")
        refresh = [b for p, b in self.posts if p == "/api/player/refresh"]
        self.assertEqual([b["kind"] for b in refresh], ["srt"])

    def test_speler_bijwerken_uit_laat_de_speler_met_rust_maar_jellyfin_wordt_wel_ververst(self):
        self.run_page(
            "setTimeout(()=>{document.querySelector('button[data-d=\"1000\"]').click();"
            "document.querySelector('#bSave').click()},2500);", wait=6000, query="?refresh=0")
        self.assertIn("/api/subtitle/save", [p for p, _ in self.posts])
        self.assertNotIn("/api/player/refresh", [p for p, _ in self.posts])
        self.assertIn("/api/item/refresh", [p for p, _ in self.posts])

    def test_opslaan_ververst_eerst_het_item_met_de_opgeslagen_tijden(self):
        self.run_page(self.SAVE, wait=6000)
        paths = [p for p, _ in self.posts]
        self.assertLess(paths.index("/api/item/refresh"), paths.index("/api/player/refresh"))
        body = [b for p, b in self.posts if p == "/api/item/refresh"][0]
        self.assertEqual((body["kind"], body["saved_path"], body["video_path"]), ("srt", SRT, VIDEO))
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


if __name__ == "__main__":
    unittest.main()

