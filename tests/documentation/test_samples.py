"""The sample checker finds samples that cannot work and labels that say too little."""
from pathlib import Path
import re
import subprocess
import sys

import pytest

pytest.importorskip("pyflakes")
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import check_samples  # noqa: E402
from check_samples import samples  # noqa: E402
from sample_names import wrong_names  # noqa: E402


def sample(code, language="python", title=""):
    return check_samples.Sample(Path("page.md"), 1, language, title, code)


@pytest.mark.parametrize("code, language, title, problem", [
    ("print(1)", "python", "", None),
    ("send(1)", "python", "", "undefined and not in the title: send"),
    ("def later():\n    send(1)", "python", "", "undefined"),
    ("send(value)", "python", "Fragment: needs send", "undefined and not in the title: value"),
    ("send(value)", "python", "Fragment: needs send, value", None),
    ("print(1)", "python", "Fragment: needs nothing", "not a fragment"),
    ("send(1)", "python", "Illustrative: needs a tool server", None),
    ("send(1)", "python", "Illustrative:", "gives no reason"),
    ("def f(:", "python", "Illustrative: needs a tool server", "line 1"),
    ("from sw4rm.router import Nothing", "python", "Illustrative: needs a tool server", "does not have"),
    ("fn main() {}", "rust", "", "needs a title"),
    ("fn main() {}", "rust", "Illustrative: needs a tool server", None),
    ("if true; then", "bash", "", "syntax error"),
    ("def process(self, nothing_like_this): ...", "python", check_samples.QUOTED, "differs from the SDK source"),
    ("def get_schema(self, content_type): ...", "python", check_samples.QUOTED, None),
])
def test_problems_that_need_no_run(code, language, title, problem):
    found = check_samples.static_problem(sample(code, language, title))
    assert found is None if problem is None else problem in found


@pytest.mark.parametrize("code, title, timeout, problem", [
    ("print(1)", "", 30, None),
    ("raise SystemExit('broken')", "", 30, "ended with status 1"),
    ("import time\ntime.sleep(60)", "", 1, "did not end"),
    ("import time\ntime.sleep(60)", check_samples.RUNS_ON, 3, None),
    ("print('done')", check_samples.RUNS_ON, 60, "ended with status 0"),
])
def test_problems_that_a_run_shows(code, title, timeout, problem):
    found = check_samples.run_problem(sample(code, title=title), timeout)
    assert found is None if problem is None else problem in found


def test_samples_are_read_with_their_place_title_and_indentation(tmp_path):
    (tmp_path / "documentation").mkdir()
    (tmp_path / "documentation/page.md").write_text(
        '=== "Python"\n    ```python title="Fragment: needs x"\n    x()\n    ```\n````markdown\n```python\n```\n````\n')
    first, nested = check_samples.samples(tmp_path)
    assert (first.line, first.title, first.code) == (2, "Fragment: needs x", "x()\n")
    assert nested.language == "markdown"


def test_every_sample_in_the_documentation_passes_without_a_run():
    problems = [f"{item}: {problem}" for item in check_samples.samples(ROOT)
                if item.language in check_samples.LANGUAGES | check_samples.SHELL
                and (problem := check_samples.static_problem(item))]
    assert problems == []


@pytest.mark.parametrize("language, code, problem", [
    ("ts", "import {\n  RouterClient,\n  RouteClient,\n} from '@sw4rm/js-sdk';", (3, "@sw4rm/js-sdk does not export RouteClient")),
    ("ts", "import { RouterClient } from '@sw4rm/js-sdk';\nconst r = new RouterClient({});\nawait r.sendMessag({});",
     (3, "RouterClient has no method sendMessag")),
    ("js", "client.call('x');\ncall(\"/sw4rm.router.RouterService/AckDeliver\")",
     (2, '"/sw4rm.router.RouterService/AckDeliver" is not an RPC in the protos')),
    ("rust", "use sw4rm_sdk::clients::{RouterClient, RouteClient};",
     (1, "sw4rm_sdk has no clients::RouteClient: RouteClient does not exist")),
    ("rust", "use sw4rm_sdk::client::RouterClient;", (1, "sw4rm_sdk has no client::RouterClient: client does not exist")),
    ("rust", "use sw4rm_sdk::proto::sw4rm::common::AgentStat;",
     (1, "sw4rm_sdk has no proto::sw4rm::common::AgentStat: AgentStat does not exist")),
    ("rust", "use sw4rm_sdk::RouterClient;\nlet mut r = RouterClient::new(a).await?;\nr\n    .send_mesage(e);",
     (4, "RouterClient has no method send_mesage")),
    ("rust", "use sw4rm_sdk::RouterClient;\nRouterClient::connect(a);", (2, "RouterClient has no function connect")),
    ("elixir", "%Sw4rm.Proto.Router.DeliveryAck{}", (1, "there is no module Sw4rm.Proto.Router.DeliveryAck")),
    ("elixir", "Sw4rm.Proto.Router.RouterService.Stub.ack_deliver(c, r)",
     (1, "Sw4rm.Proto.Router.RouterService.Stub has no function ack_deliver")),
    ("lisp", "(sw4rm-sdk:call-rpc client)", (1, "the package sw4rm-sdk does not export call-rpc")),
])
def test_a_name_that_the_sdk_does_not_have_is_found_with_its_line(language, code, problem):
    assert wrong_names(language, code) == [problem]


def test_a_package_can_be_in_several_protos():
    code = 'call("/sw4rm.scheduler.SchedulerService/SubmitTask"); ' \
           'call("/sw4rm.scheduler.SchedulerPolicyService/HitlAction")'
    assert wrong_names("js", code) == []


def test_every_name_in_a_page_is_really_checked():
    """Break each checked name in the pages, one at a time; each must be reported."""
    names = {"ts": r"new (\w+Client)\(", "typescript": r"new (\w+Client)\(", "rust": r"(\w+Client)::new", "elixir": r"(Stub)\.",
             "lisp": r"sw4rm-sdk:([\w-]+)"}
    checked = 0
    for sample in samples(ROOT):
        for name in set(re.findall(names.get(sample.language, r"(?!)"), sample.code)):
            checked += 1
            broken = re.sub(rf"\b{name}\b", f"{name}x", sample.code)
            assert wrong_names(sample.language, broken), f"{sample}: {name}"
    assert checked > 30


def test_the_message_names_the_page_and_the_line(tmp_path):
    (tmp_path / "documentation").mkdir()
    (tmp_path / "documentation/page.md").write_text(
        "# Page\n\n```ts title=\"Illustrative: x\"\n// first\nimport { Nothing } from '@sw4rm/js-sdk';\n```\n")
    result = subprocess.run([sys.executable, str(ROOT / "scripts/check_samples.py"), "--static", "--root", str(tmp_path)],
                            text=True, capture_output=True)
    assert result.returncode == 1
    assert "documentation/page.md:5: @sw4rm/js-sdk does not export Nothing" in result.stdout
