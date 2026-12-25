"""Docker images must contain the files their services need. No Docker is used.
The Helm chart is rendered when helm is installed.

Each image's file system is modelled from its COPY steps, using only what a
clean checkout has: files Git does not ignore, minus those .dockerignore leaves out.
"""
from __future__ import annotations

import ast
import json
import posixpath
import re
import shlex
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _git_files(*args: str) -> set[str]:
    output = subprocess.run(
        ['git', 'ls-files', '-z', *args], cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout
    return {name for name in output.split('\0') if name}


# New files that are not committed yet count too; ignored ones never do.
REPO_FILES = {
    name for name in _git_files('-c', '-o', '--exclude-standard') if (ROOT / name).is_file()
}
DOCKERFILES = sorted(name for name in REPO_FILES if Path(name).name.startswith('Dockerfile'))
COMPOSE_FILES = sorted(name for name in REPO_FILES if Path(name).match('docker-compose*.yml'))
HELM_CHART = ROOT / 'sdks/py_sdk/reference-services/helm/sw4rm-reference-services'


@lru_cache
def _context() -> frozenset[str]:
    """Files a build from a clean checkout can copy.

    Git reads the .dockerignore patterns used here (`**/name` and full paths)
    the same way Docker does.
    """
    return frozenset(
        REPO_FILES
        - _git_files('-c', '-i', '-X', '.dockerignore')
        - _git_files('-o', '-i', '-X', '.dockerignore')
    )


def _steps(dockerfile: str) -> list[tuple[str, str]]:
    lines = (ROOT / dockerfile).read_text(encoding='utf-8').splitlines()
    text = '\n'.join(line for line in lines if not line.lstrip().startswith('#'))
    steps = []
    for line in re.sub(r'\\\n', ' ', text).splitlines():
        if line.strip():
            instruction, _, rest = line.strip().partition(' ')
            steps.append((instruction.upper(), rest.strip()))
    return steps


def _copied(source: str, target: str, files: dict[str, str]) -> dict[str, str]:
    """Return image path -> origin for one COPY source."""
    source = source.removeprefix('./').rstrip('/') or '.'
    if source in files:
        if target.endswith('/'):
            target += posixpath.basename(source)
        return {posixpath.normpath(target): files[source]}
    prefix = '' if source == '.' else source + '/'
    return {
        posixpath.join(posixpath.normpath(target), name[len(prefix):]): origin
        for name, origin in files.items() if name.startswith(prefix)
    }


class Image:
    """The repository files, working directory and command of a built image."""

    def __init__(self, dockerfile: str) -> None:
        self.missing: list[str] = []
        stages: dict[str, dict[str, str]] = {}
        context = {name: name for name in _context()}
        self.files: dict[str, str] = {}
        for instruction, rest in _steps(dockerfile):
            if instruction == 'FROM':
                self.files, self.workdir, self.command = {}, '/', []
                name = re.search(r'\sAS\s+(\S+)$', rest, re.IGNORECASE)
                stages[name[1] if name else str(len(stages))] = self.files
            elif instruction == 'WORKDIR':
                self.workdir = posixpath.normpath(posixpath.join(self.workdir, rest))
            elif instruction == 'CMD':
                self.command = json.loads(rest)
            elif instruction in {'COPY', 'ADD'}:
                self._copy(shlex.split(rest), stages, context)

    def _copy(self, words, stages, context) -> None:
        stage = next((w.split('=', 1)[1] for w in words if w.startswith('--from=')), None)
        *sources, target = [word for word in words if not word.startswith('--')]
        trailing = '/' if target.endswith('/') or len(sources) > 1 else ''
        target = posixpath.normpath(posixpath.join(self.workdir, target)) + trailing
        for source in sources:
            found = _copied(source, target, context if stage is None else stages[stage])
            # Another stage can also hold files its RUN steps made.
            if not found and stage is None:
                self.missing.append(source)
            self.files.update(found)


def _python_imports(path: str) -> set[str]:
    """Top-level modules imported anywhere in a file, also inside functions."""
    names: set[str] = set()
    for node in ast.walk(ast.parse((ROOT / path).read_text(encoding='utf-8'))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module)
            names.update(f'{node.module}.{alias.name}' for alias in node.names)
    return names


def _missing_python(image: Image) -> set[str]:
    """Return repository modules that the command imports but cannot find."""
    args = image.command[1:]
    if args[0] == '-m':
        entry = args[1].replace('.', '/') + '.py'
        source_root = '.'
    else:
        entry = args[0]
        started = image.files.get(posixpath.join(image.workdir, entry))
        source_root = posixpath.dirname(started) if started else None
    todo, seen, missing = [entry], set(), set()
    while todo:
        module = todo.pop()
        if module in seen:
            continue
        seen.add(module)
        origin = image.files.get(posixpath.join(image.workdir, module))
        if origin is None:
            missing.add(module)
            continue
        for name in _python_imports(origin):
            path = name.replace('.', '/')
            for candidate in (f'{path}.py', f'{path}/__init__.py'):
                # In the repository it sits next to the service, so it is ours.
                home = source_root if source_root is not None else posixpath.dirname(origin)
                if posixpath.normpath(posixpath.join(home, candidate)) in REPO_FILES:
                    todo.append(candidate)
    return missing


def _missing_node(image: Image) -> set[str]:
    """Return relative imports and .proto files the command cannot find."""
    todo, seen, missing = [posixpath.join(image.workdir, image.command[-1])], set(), set()
    while todo:
        path = todo.pop()
        if path in seen:
            continue
        seen.add(path)
        if path not in image.files:
            missing.add(path)
            continue
        text = (ROOT / image.files[path]).read_text(encoding='utf-8')
        folder = posixpath.dirname(path)
        for name in re.findall(r"""(?:from|import)\s*\(?\s*['"](\.[^'"]+)['"]""", text):
            todo.append(posixpath.normpath(posixpath.join(folder, re.sub(r'\.js$', '.ts', name))))
        for name in re.findall(r"""__dirname,\s*['"]([^'"]+\.proto)['"]""", text):
            proto = posixpath.normpath(posixpath.join(folder, name))
            if proto not in image.files:
                missing.add(proto)
    return missing


def _missing_rust(dockerfile: str) -> set[str]:
    """Return crate files and protos that the build stage does not have."""
    tomllib = pytest.importorskip('tomllib')
    text = (ROOT / dockerfile).read_text(encoding='utf-8')
    built = set(re.findall(r'--bin\s+([\w-]+)', text))
    # The build stage is everything before the last FROM.
    stage = Image.__new__(Image)
    stage.missing, stage.files, stage.workdir, crate = [], {}, '/', None
    for instruction, rest in _steps(dockerfile):
        if instruction == 'WORKDIR':
            stage.workdir = posixpath.normpath(posixpath.join(stage.workdir, rest))
        elif instruction == 'COPY' and '--from=' not in rest:
            stage._copy(shlex.split(rest), {}, {name: name for name in _context()})
        elif instruction == 'RUN' and 'cargo build' in rest:
            crate = stage.workdir
            break
    assert crate, f'{dockerfile} never runs cargo build'

    def at(folder: str, name: str) -> str:
        return posixpath.normpath(posixpath.join(folder, name))

    wanted, todo = set(), [crate]
    while todo:
        folder = todo.pop()
        manifest = at(folder, 'Cargo.toml')
        wanted.add(manifest)
        if manifest not in stage.files:
            continue
        cargo = tomllib.loads((ROOT / stage.files[manifest]).read_text(encoding='utf-8'))
        wanted.update({at(folder, 'src/lib.rs'), at(folder, 'build.rs')})
        wanted.update(at(folder, item['path']) for item in cargo.get('bin', []))
        todo.extend(
            at(folder, dependency['path']) for dependency in cargo['dependencies'].values()
            if isinstance(dependency, dict) and 'path' in dependency
        )
        if folder == crate:
            wanted.add(at(folder, 'Cargo.lock'))
            known = {item['name'] for item in cargo['bin']}
            assert built and built <= known, f'unknown binaries: {built - known}'
            script = (ROOT / stage.files[at(folder, 'build.rs')]).read_text(encoding='utf-8')
            protos = re.search(r'PathBuf::from\("([^"]+)"\)', script)[1]
            wanted.update(
                at(at(folder, protos), name) for name in re.findall(r'join\("(\w+\.proto)"\)', script)
            )
    # The final image must start a binary that it copies out of the build.
    command = Image(dockerfile).command[0]
    if posixpath.basename(command) not in built or f'release/{posixpath.basename(command)} ' not in text:
        wanted.add(command)
    return wanted - set(stage.files)


@pytest.mark.parametrize('dockerfile', DOCKERFILES)
def test_copied_paths_exist_in_a_clean_checkout(dockerfile):
    assert Image(dockerfile).missing == []


@pytest.mark.parametrize('dockerfile', DOCKERFILES)
def test_image_has_every_local_file_the_service_loads(dockerfile):
    program = Image(dockerfile).command[0]
    if program == 'python':
        missing = _missing_python(Image(dockerfile))
    elif program == 'node':
        missing = _missing_node(Image(dockerfile))
    else:
        missing = _missing_rust(dockerfile)
    assert missing == set()


@pytest.mark.parametrize('compose_file', COMPOSE_FILES)
def test_compose_services_build_and_find_each_other(compose_file):
    yaml = pytest.importorskip('yaml')
    folder = (ROOT / compose_file).parent
    services = yaml.safe_load((ROOT / compose_file).read_text(encoding='utf-8'))['services']
    for name, service in services.items():
        if service.get('restart') == 'no':
            continue  # Runs once; see test_one_shot_services_finish_first.
        context = (folder / service['build']['context']).resolve()
        assert context == ROOT, name
        assert service['build']['dockerfile'] in DOCKERFILES, name
        check = service['healthcheck']['test']
        assert check, name
        if check[1] == 'python':
            compile(check[3], name, 'exec')
            # grpc.Channel has no channel_ready(); that check could never pass.
            assert '.channel_ready(' not in check[3], name
    # Inside a container, the default "localhost" is the scheduler itself. A
    # stack can hold several swarms; each scheduler uses the ones beside it.
    schedulers = [name for name in services if name.endswith('scheduler')]
    assert schedulers
    for name in schedulers:
        environment = services[name]['environment']
        prefix = name.removesuffix('scheduler')
        for role, default_port in (('router', 50051), ('registry', 50052)):
            peer = services[prefix + role]
            assert environment[f'{role.upper()}_HOST'] == prefix + role
            listens = (peer.get('environment') or {}).get(f'{role.upper()}_PORT', default_port)
            assert int(environment.get(f'{role.upper()}_PORT', default_port)) == int(listens)


# The stacks of the SDKs' reference services are tested with those services.
OWN_COMPOSE_FILES = ['docker-compose.yml', 'tests/inter_swarm_testbed/docker-compose.multi-swarm.yml']


@pytest.mark.parametrize('compose_file', OWN_COMPOSE_FILES)
def test_compose_publishes_on_loopback_and_restarts(compose_file):
    yaml = pytest.importorskip('yaml')
    services = yaml.safe_load((ROOT / compose_file).read_text(encoding='utf-8'))['services']
    for name, service in services.items():
        if service.get('restart') == 'no':
            assert 'ports' not in service, name
            continue
        assert service['restart'] == 'unless-stopped', name
        assert service['ports'], name
        assert all(str(port).startswith('127.0.0.1:') for port in service['ports']), name
        # A service that listens on loopback in its container cannot be published.
        setting = 'A2A_HTTP_HOST' if name == 'a2a-gateway' else 'REFERENCE_BIND_HOST'
        assert service['environment'][setting] == '0.0.0.0', name


@pytest.mark.parametrize('compose_file', COMPOSE_FILES)
def test_one_shot_services_finish_first(compose_file):
    """Whoever shares a volume with a one-shot service waits for it to succeed."""
    yaml = pytest.importorskip('yaml')
    services = yaml.safe_load((ROOT / compose_file).read_text(encoding='utf-8'))['services']

    def volumes(service):
        return {str(volume).partition(':')[0] for volume in service.get('volumes', [])}

    for name, once in services.items():
        if once.get('restart') != 'no':
            continue
        for other, service in services.items():
            if other != name and volumes(service) & volumes(once):
                condition = service['depends_on'][name]['condition']
                assert condition == 'service_completed_successfully', other


def test_volumes_of_older_releases_are_given_to_the_service_user():
    yaml = pytest.importorskip('yaml')
    compose = yaml.safe_load((ROOT / 'docker-compose.yml').read_text(encoding='utf-8'))
    owner = compose['services']['volume-owner']
    assert {volume.partition(':')[0] for volume in owner['volumes']} == set(compose['volumes'])
    for name, service in compose['services'].items():
        if name != 'volume-owner' and service.get('volumes'):
            dockerfile = (ROOT / service['build']['dockerfile']).read_text(encoding='utf-8')
            assert f"--uid {owner['entrypoint'][4]} sw4rm" in dockerfile, name


def test_the_gateway_health_check_asks_for_health():
    yaml = pytest.importorskip('yaml')
    compose = yaml.safe_load((ROOT / 'docker-compose.yml').read_text(encoding='utf-8'))
    assert '/healthz' in compose['services']['a2a-gateway']['healthcheck']['test'][-1]


def test_helm_scheduler_finds_the_other_services():
    yaml = pytest.importorskip('yaml')
    if shutil.which('helm') is None:
        pytest.skip('helm is not installed')
    rendered = subprocess.run(
        ['helm', 'template', 'demo', str(HELM_CHART),
         *(f'--set=services.{name}.repository=example.invalid/{name}' for name in ('registry', 'router', 'scheduler'))],
        capture_output=True, text=True, check=True,
    ).stdout
    resources = [item for item in yaml.safe_load_all(rendered) if item]
    names = {item['metadata']['name'] for item in resources if item['kind'] == 'Service'}
    scheduler = next(item for item in resources if item['kind'] == 'Deployment'
                     and item['metadata']['name'].endswith('-scheduler'))
    container = scheduler['spec']['template']['spec']['containers'][0]
    environment = {item['name']: item['value'] for item in container['env']}
    for role in ('router', 'registry'):
        host = environment[f'{role.upper()}_HOST']
        assert host in names and host.endswith(f'-{role}')
