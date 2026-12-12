import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from apptest import webapp  # noqa: E402
except ImportError as exc:
    raise unittest.SkipTest(f"flask indisponivel: {exc}")

TEMPLATE = Path(__file__).resolve().parents[1] / "templates" / "dashboard.html"
API_LITERAL = re.compile(r"""['"`](/api/[^'"`?$]*)""")


def api_paths(html: str) -> set[str]:
    out = set()
    for raw in API_LITERAL.findall(html):
        path = raw.split("'+")[0].split('"+')[0]
        out.add(path)
    return out


def matches_rule(path: str, rules: list[str]) -> bool:
    """Exact match (variable segments accept anything), or a prefix ending in '/' of a rule with
    variables (literal like '/api/auto/queue/' + id + '/' + action)."""
    for rule in rules:
        pattern = "^" + re.sub(r"<[^>]+>", "[^/]+", rule) + "$"
        if re.match(pattern, path):
            return True
        if "<" in rule and path.endswith("/") and rule.startswith(path):
            return True
    return False

class DashboardTemplateTests(unittest.TestCase):
    def setUp(self):
        self.client = webapp.app.test_client()

    def test_root_serves_dashboard(self):
        html = self.client.get("/").get_data(as_text=True)
        for marker in ('id="conteudo-acervo"', 'id="etapas-pipeline"', 'id="conteudo-automacao"',
                       'id="conteudo-manual"', 'id="conteudo-config"', 'id="conteudo-historico"'):
            self.assertIn(marker, html)

    def test_every_api_path_in_template_exists(self):
        rules = [r.rule for r in webapp.app.url_map.iter_rules() if r.rule.startswith("/api/")]
        paths = api_paths(TEMPLATE.read_text(encoding="utf-8"))
        self.assertTrue(paths)
        missing = sorted(p for p in paths if not matches_rule(p, rules))
        self.assertEqual(missing, [])

    def test_hidden_attribute_always_hides(self):
        # classes such as .aviso-sma set display:flex, which beats the hidden attribute;
        # the panel toggles .hidden everywhere (e.g. the ✕ of the SMA notice)
        css = TEMPLATE.read_text(encoding="utf-8")
        self.assertRegex(css, r"\[hidden\]\s*\{\s*display\s*:\s*none\s*!important")

    def test_javascript_parses(self):
        import shutil
        import subprocess
        import tempfile
        node = shutil.which("node")
        if not node:
            self.skipTest("node indisponível")
        html = TEMPLATE.read_text(encoding="utf-8")
        scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
        self.assertTrue(scripts)
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tmp:
            tmp.write("\n".join(scripts))
        try:
            result = subprocess.run([node, "--check", tmp.name], capture_output=True, text=True)
        finally:
            Path(tmp.name).unlink()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_matcher_rejects_unknown(self):
        rules = ["/api/auto/queue/<item_id>/<action>", "/api/overview"]
        self.assertTrue(matches_rule("/api/auto/queue/", rules))
        self.assertTrue(matches_rule("/api/overview", rules))
        self.assertFalse(matches_rule("/api/nada", rules))
        self.assertFalse(matches_rule("/api/overview/x", rules))


class StageTimerTests(unittest.TestCase):
    """The "há Xs" of the current stage was frozen at 0s: nothing redrew it between runner messages."""

    def test_stage_time_ticks_on_server_clock(self):
        html = (Path(__file__).resolve().parents[1] / "templates" / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("setInterval(() => { if (job.running) desenharEtapas(); }, 1000)", html)
        self.assertIn("dados.server_time", html)
        self.assertNotIn("Date.now() / 1000 - desde", html)


class HistoryTotalTimeTests(unittest.TestCase):
    def test_history_times_show_total(self):
        html = (Path(__file__).resolve().parents[1] / "templates" / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("function temposHistorico(t)", html)
        self.assertIn("const tempos = temposHistorico(i.timings);", html)


if __name__ == "__main__":
    unittest.main()


class DashboardPortabilityTests(unittest.TestCase):
    """The panel also runs behind a reverse proxy under a sub-path (https://host/mm/) and inside the
    phone browser, which loses sessionStorage when it discards the tab."""

    html = TEMPLATE.read_text(encoding="utf-8")

    def test_requests_are_relative_to_the_page(self):
        calls = re.findall(r"(?:fetch|EventSource)\(([^,)]+)", self.html)
        self.assertTrue(calls)
        for arg in calls:
            self.assertIn("urlPainel(", arg, f"request not relative to the page: {arg}")
        self.assertRegex(self.html, r"function urlPainel\(")

    def test_acervo_state_survives_tab_discard(self):
        self.assertNotIn("sessionStorage", self.html)
        self.assertIn("localStorage.setItem('mm-acervo'", self.html)
        self.assertIn("ACERVO_VALIDADE_MS", self.html)


class DashboardModesTests(unittest.TestCase):
    html = TEMPLATE.read_text(encoding="utf-8")
    MODES = ["full", "video", "audio", "legendas", "video+legendas", "audio+legendas", "video+audio"]

    def test_manual_offers_every_mode(self):
        select = re.search(r'<select id="m-mode">(.*?)</select>', self.html, re.S).group(1)
        self.assertEqual(re.findall(r'<option value="([^"]+)"', select), self.MODES)

    def test_acervo_offers_every_mode(self):
        lista = re.search(r"const MODOS = \[([^\]]*)\]", self.html).group(1)
        self.assertEqual(re.findall(r"'([^']+)'", lista), self.MODES)
        self.assertIn("MODOS.map(", self.html)


class DashboardJobModeTests(unittest.TestCase):
    html = TEMPLATE.read_text(encoding="utf-8")

    def test_running_job_shows_its_mode(self):
        self.assertIn('id="modo-atual"', self.html)
        corpo = re.search(r"function acompanharJob\(ativo\) \{(.*?)\n\}", self.html, re.S).group(1)
        self.assertIn("ativo.mode", corpo)
        self.assertIn("#modo-atual", corpo)


class DashboardBatchStageTests(unittest.TestCase):
    html = TEMPLATE.read_text(encoding="utf-8")

    def test_queue_labels_batch_items_by_their_stage(self):
        corpo = re.search(r"function textoStatus\(i\) \{(.*?)\n\}", self.html, re.S).group(1)
        self.assertIn("batch_stage", corpo)
        self.assertIn("FASE_LOTE", corpo)
        self.assertIn("waiting: 'aguardando no lote'", self.html)
        self.assertIn("seloStatus(i)", self.html)


class DashboardQueueSortTests(unittest.TestCase):
    html = TEMPLATE.read_text(encoding="utf-8")

    def test_queue_has_position_column_and_every_column_sorts(self):
        cab = re.search(r'<thead id="fila-cabecalho"><tr>(.*?)</tr></thead>', self.html, re.S).group(1)
        ths = re.findall(r"<th([^>]*)>([^<]*)</th>", cab)
        self.assertEqual(ths[0][1], "#")
        chaves = [re.search(r'data-ordenar="([^"]+)"', a).group(1) for a, t in ths if t]
        self.assertEqual(chaves, ["pos", "item", "status", "modo", "categoria", "origem", "obs", "quando"])
        corpo = re.search(r"const CHAVES_FILA = \{(.*?)\n\};", self.html, re.S).group(1)
        for chave in chaves:
            self.assertIn(f"{chave}:", corpo)
        self.assertIn("i.position", corpo)


class DashboardAnalysisSummaryTests(unittest.TestCase):
    html = TEMPLATE.read_text(encoding="utf-8")

    def test_analysis_table_has_part_columns(self):
        cab = re.search(r'<thead><tr><th><input type="checkbox" id="ac-an-todos"[^>]*></th>(.*?)</tr></thead>',
                        self.html, re.S).group(1)
        titulos = re.findall(r"<th[^>]*>([^<]*)</th>", cab)
        self.assertEqual(titulos, ["Título", "Arquivo", "Tamanho", "Via", "Vídeo", "Áudio", "Legendas", "Modo",
                                   "Observação"])

    def test_row_uses_summary_and_keeps_it(self):
        linha = re.search(r"function linhaAnalise\(i, n\) \{(.*?)\n\}", self.html, re.S).group(1)
        self.assertIn("celulaParte(i.summary", linha)
        self.assertEqual((linha.count("<td"), linha.count("celulaParte(")), (7, 3))
        self.assertIn("summary: r.summary", self.html)
        self.assertIn("i.summary", re.search(r"const assinatura = JSON.stringify\(\[(.*?)\]\)", self.html).group(1))


class DashboardAcervoTitleTests(unittest.TestCase):
    html = TEMPLATE.read_text(encoding="utf-8")

    def test_title_field_is_sent_and_restored(self):
        self.assertIn('id="ac-titulo"', self.html)
        filtros = re.search(r"function filtrosAcervo\(\) \{(.*?)\n\}", self.html, re.S).group(1)
        self.assertIn("title: $('#ac-titulo').value.trim()", filtros)
        self.assertEqual(self.html.count("$('#ac-titulo').value = f.title || ''"), 2)

    def test_enter_in_title_searches(self):
        self.assertIn("$('#ac-titulo').addEventListener('keydown'", self.html)
