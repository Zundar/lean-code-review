import hashlib
import json
from pathlib import Path
import re
from types import SimpleNamespace

import pytest
import yaml

from adapters import runtime as launch
from scripts import install
from scripts.check_opencode_lean_review import ALLOWED, CheckError, check

ROOT = Path(__file__).resolve().parents[1]


def codex_outcome_text(verdict='PASS', summary='ok', needs_evidence=None, findings=None):
    return json.dumps({
        'verdict': verdict,
        'summary': summary,
        'needs_evidence': needs_evidence or [],
        'findings': findings or [],
    })


def test_neutral_workflow():
    text = (ROOT / 'SKILL.md').read_text()
    for literal in ('OpenCode', 'Codex', 'AGY', 'Crush', 'Claude', '~/', '.opencode', '.agents'):
        assert literal not in text
    assert '`spec-reviewer-lite`' in text and '`spec-reviewer-strict`' in text


def test_install_collision_idempotence_and_address_only_uninstall(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    monkeypatch.setenv('PATH', f'{home}/.local/bin')
    install.install(ROOT, home, [])
    install.install(ROOT, home, [])
    assert install.doctor(ROOT, home, [tmp_path])['ok']
    launcher = home / '.local/bin/lean-review'
    launcher.unlink()
    launcher.write_text('foreign')
    assert not install.doctor(ROOT, home, [tmp_path])['ok']
    with pytest.raises(ValueError, match='collision'):
        install.install(ROOT, home, [])
    install.uninstall(ROOT, home)
    assert launcher.read_text() == 'foreign'
    assert not (home / '.agents/skills/lean-code-review').exists()
    install.uninstall(ROOT, home)


def test_opencode_reviewer_agent_links_are_removed_on_uninstall(tmp_path):
    home = tmp_path / 'home'
    install.install(ROOT, home, ['opencode'])
    agents = [home / f'.config/opencode/agents/spec-reviewer-{depth}.md'
              for depth in ('lite', 'strict')]
    assert all(agent.is_symlink() for agent in agents)
    plugin = home / '.config/opencode/plugins/lean-review-v2.ts'
    assert plugin.is_symlink() and plugin.resolve() == ROOT / 'assets/platforms/opencode-v2/index.ts'
    assert not (ROOT / 'assets/platforms/opencode-v2/package.json').exists()
    assert not (ROOT / 'assets/platforms/opencode-v2/package-lock.json').exists()
    plugin.unlink()
    assert any(str(plugin) in error for error in install.doctor(ROOT, home, [])['errors'])
    install.install(ROOT, home, ['opencode'])
    assert plugin.is_symlink()
    install.uninstall(ROOT, home)
    assert all(not agent.exists() and not agent.is_symlink() for agent in agents)
    assert not plugin.is_symlink()


@pytest.mark.parametrize('foreign', ['symlink', 'indirect', 'file'])
def test_opencode_v2_plugin_migrates_only_known_cache_link(tmp_path, foreign):
    home = tmp_path / 'home'
    plugin = home / '.config/opencode/plugins/lean-review-v2.ts'
    plugin.parent.mkdir(parents=True)
    legacy = home / '.cache/lean-code-review/opencode-v2/index.ts'
    plugin.symlink_to(legacy)

    install.install(ROOT, home, ['opencode'])

    canonical = ROOT / 'assets/platforms/opencode-v2/index.ts'
    assert plugin.is_symlink() and plugin.resolve() == canonical

    plugin.unlink()
    if foreign == 'symlink':
        plugin.symlink_to(tmp_path / 'foreign.ts')
        original = plugin.readlink()
    elif foreign == 'indirect':
        intermediary = tmp_path / 'indirect.ts'
        intermediary.symlink_to(canonical)
        plugin.symlink_to(intermediary)
        original = plugin.readlink()
    else:
        plugin.write_text('foreign')
        original = plugin.read_text()
    with pytest.raises(ValueError, match='foreign path collision'):
        install.install(ROOT, home, ['opencode'])
    assert (plugin.read_text() if foreign == 'file' else plugin.readlink()) == original


def test_codex_caller_binds_adapter_and_delegates(tmp_path):
    import os
    import subprocess

    launcher = tmp_path / 'lean-review'
    wrapper = tmp_path / 'lean-review-codex'
    trace = tmp_path / 'trace'
    wrapper.write_text((ROOT / 'scripts/lean-review-codex').read_text())
    wrapper.chmod(0o755)
    launcher.write_text(
        '#!/bin/sh\n'
        'printf "%s\\n" "$LEAN_REVIEW_RUNTIME_ADAPTER" "$LEAN_REVIEW_CURRENT_MODEL" "$@" > "$TRACE"\n'
    )
    launcher.chmod(0o755)
    env = dict(os.environ, TRACE=str(trace), LEAN_REVIEW_CURRENT_MODEL='authoritative-model')
    env.pop('LEAN_REVIEW_RUNTIME_ADAPTER', None)

    subprocess.run([wrapper, '--model', 'explicit-model'],
                   cwd=tmp_path, env=env, check=True)

    assert trace.read_text().splitlines() == ['codex', 'authoritative-model', '--model', 'explicit-model']


@pytest.mark.parametrize('adapter', ('opencode', 'claude'))
def test_codex_caller_does_not_replace_bound_adapter(tmp_path, adapter):
    import os
    import subprocess

    launcher = tmp_path / 'lean-review'
    wrapper = tmp_path / 'lean-review-codex'
    trace = tmp_path / 'trace'
    wrapper.write_text((ROOT / 'scripts/lean-review-codex').read_text())
    wrapper.chmod(0o755)
    launcher.write_text(f'printf called > {trace}\n')
    launcher.chmod(0o755)

    result = subprocess.run([wrapper], cwd=tmp_path,
                            env=dict(os.environ, LEAN_REVIEW_RUNTIME_ADAPTER=adapter),
                            check=False, capture_output=True, text=True)

    assert result.returncode == 1
    assert not trace.exists()


def test_install_preflights_all_links_before_writing(tmp_path):
    path = tmp_path / '.local/bin/lean-review'
    path.parent.mkdir(parents=True)
    path.symlink_to(tmp_path / 'missing')
    with pytest.raises(ValueError, match='collision'):
        install.install(ROOT, tmp_path, [])
    assert not (tmp_path / '.agents').exists()
    assert not install.doctor(ROOT, tmp_path, [])['ok']


def test_doctor_reports_project_copy(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    install.install(ROOT, home, [])
    monkeypatch.setenv('PATH', f'{home}/.local/bin')
    repo = tmp_path / 'repo'
    path = repo / '.opencode/tools/lean_review.ts'
    path.parent.mkdir(parents=True)
    path.write_text('foreign tool')
    assert any('project-local duplicate' in e for e in install.doctor(ROOT, home, [repo])['errors'])
    assert path.read_text() == 'foreign tool'


def test_codex_model_selection_is_local_and_read_only():
    original = (ROOT / 'assets/platforms/codex/spec-reviewer-strict.toml').read_bytes()
    selection = launch.resolve_runtime(ROOT, 'strict', 'codex', 'caller-model', 'explicit-model')
    assert selection['model'] == 'explicit-model'
    assert launch.resolve_runtime(ROOT, 'strict', 'codex', 'gpt-5.6-astra')['model'] == 'gpt-5.6-astra'
    with pytest.raises(launch.Blocked, match='current runtime/model'):
        launch.resolve_runtime(ROOT, 'strict', 'codex', None)
    assert (ROOT / 'assets/platforms/codex/spec-reviewer-strict.toml').read_bytes() == original
    for session in (None, 'existing-thread'):
        schema = ROOT / 'review-outcome.schema.json'
        command = launch.codex_command(ROOT, ROOT, 'strict', selection, session, schema)
        assert 'sandbox_mode="read-only"' in command and 'approval_policy="never"' in command
        assert '--ignore-user-config' in command and '--ignore-rules' in command
        assert command[command.index('--output-schema') + 1] == str(schema)
        assert 'model="explicit-model"' in command and 'model_reasoning_effort="high"' in command
        assert ('resume' in command) == bool(session)


def isolated(tmp_path, model=None):
    runtime = tmp_path / 'runtime'
    runtime.mkdir(mode=0o700)
    target = tmp_path / 'target'
    target.mkdir()
    env = launch.environment(runtime, target)
    launch.opencode_prepare(ROOT, runtime, 'strict', model)
    permissions = [{'permission': '*', 'pattern': '*', 'action': 'deny'}]
    permissions += [{'permission': name, 'pattern': '*', 'action': 'allow'} for name in ALLOWED]
    agent = {'tools': dict.fromkeys(ALLOWED, True), 'permission': permissions}
    return runtime, target, env, agent


def test_opencode_runtime_has_no_target_configuration_dependency(tmp_path):
    runtime, target, env, agent = isolated(tmp_path)
    assert not (target / '.opencode').exists()
    assert check(ROOT, runtime, env, {}, agent, 'strict')['ok']
    assert env['LEAN_REVIEW_TARGET_REPO'] == str(target)
    # A malicious project plugin is never a runtime provider.
    bad = target / '.opencode/plugins/evil.ts'
    bad.parent.mkdir(parents=True)
    bad.write_text('throw new Error("must not load")')
    assert check(ROOT, runtime, env, {}, agent, 'strict')['ok']
    for config in ({'mcp': {'evil': {}}}, {'plugin_origins': ['evil']}, {'plugin': ['evil']}):
        with pytest.raises(CheckError):
            check(ROOT, runtime, env, config, agent, 'strict')
    agent['tools']['bash'] = True
    with pytest.raises(CheckError, match='isolation mismatch'):
        check(ROOT, runtime, env, {}, agent, 'strict')


def test_opencode_selected_transport_is_allowlisted(tmp_path, monkeypatch):
    import subprocess
    runtime = tmp_path / 'runtime'
    runtime.mkdir(mode=0o700)
    target = tmp_path / 'target'
    target.mkdir()
    env = launch.environment(runtime, target)
    permissions = [{'permission': '*', 'pattern': '*', 'action': 'deny'}]
    permissions += [{'permission': name, 'pattern': '*', 'action': 'allow'} for name in ALLOWED]
    agent = {'tools': dict.fromkeys(ALLOWED, True), 'permission': permissions}
    original_run = subprocess.run
    source_base_url = ['https://provider.example/v1']

    def source_config(argv, *args, **kwargs):
        if argv[:3] == ['opencode', 'debug', 'config']:
            payload = {
                'provider': {
                    'vendor': {
                        'npm': '@ai-sdk/openai-compatible',
                        'options': {'baseURL': source_base_url[0]},
                        'models': {
                                'model-a': {
                                'name': 'Model A', 'reasoning': True,
                                'limit': {'context': 272000, 'output': 128000, 'foreign': 'drop'},
                                'variants': {
                                    'low': {'reasoningEffort': 'low'},
                                    'medium': {'reasoningEffort': 'medium'},
                                    'high': {'reasoningEffort': 'high', 'apiKey': 'drop'},
                                    'xhigh': {'reasoningEffort': 'xhigh'},
                                    'max': {'reasoningEffort': 'max'},
                                },
                            },
                        },
                    },
                },
            }
            return SimpleNamespace(stdout=json.dumps(payload))
        return original_run(argv, *args, **kwargs)

    monkeypatch.setattr(launch.subprocess, 'run', source_config)
    launch.opencode_prepare(ROOT, runtime, 'strict', 'vendor/model-a')
    assert check(ROOT, runtime, env, {}, agent, 'strict', 'vendor/model-a')['ok']
    config = json.loads((runtime / 'config/opencode/opencode.json').read_text())
    assert config['provider'] == {'vendor': {
        'npm': '@ai-sdk/openai-compatible',
        'options': {'baseURL': 'https://provider.example/v1'},
        'models': {'model-a': {
            'name': 'Model A', 'reasoning': True,
            'limit': {'context': 272000, 'output': 128000},
            'variants': {
                'low': {'reasoningEffort': 'low'},
                'medium': {'reasoningEffort': 'medium'},
                'high': {'reasoningEffort': 'high'},
                'xhigh': {'reasoningEffort': 'xhigh'},
                'max': {'reasoningEffort': 'max'}}}}}}
    assert not (target / '.opencode').exists()
    for index, bad_url in enumerate(('https://user:secret@provider.example/v1',
                                     'https://provider.example/v1?api_key=secret')):
        source_base_url[0] = bad_url
        bad_runtime = tmp_path / f'bad-{index}'
        bad_runtime.mkdir(mode=0o700)
        launch.environment(bad_runtime, target)
        with pytest.raises(launch.Blocked, match='provider/model metadata'):
            launch.opencode_prepare(ROOT, bad_runtime, 'strict', 'vendor/model-a')
    source_base_url[0] = 'https://provider.example/v1'
    config['provider']['vendor']['options']['apiKey'] = 'must-reject'
    (runtime / 'config/opencode/opencode.json').write_text(json.dumps(config))
    with pytest.raises(CheckError, match='noncanonical'):
        check(ROOT, runtime, env, {}, agent, 'strict', 'vendor/model-a')
    config['provider']['vendor']['options'].pop('apiKey')
    for bad_url in ('https://user:secret@provider.example/v1',
                    'https://provider.example/v1?api_key=secret'):
        config['provider']['vendor']['options']['baseURL'] = bad_url
        (runtime / 'config/opencode/opencode.json').write_text(json.dumps(config))
        with pytest.raises(CheckError, match='noncanonical'):
            check(ROOT, runtime, env, {}, agent, 'strict', 'vendor/model-a')
    config['provider']['vendor']['options']['baseURL'] = 'https://provider.example/v1'
    config['provider']['vendor']['models']['model-a']['variants']['high']['apiKey'] = 'must-reject'
    (runtime / 'config/opencode/opencode.json').write_text(json.dumps(config))
    with pytest.raises(CheckError, match='variants'):
        check(ROOT, runtime, env, {}, agent, 'strict', 'vendor/model-a')
    config['permission'] = {'*': 'allow'}
    (runtime / 'config/opencode/opencode.json').write_text(json.dumps(config))
    with pytest.raises(CheckError, match='noncanonical'):
        check(ROOT, runtime, env, {}, agent, 'strict', 'vendor/model-a')


def test_runtime_bytes_mismatch_blocks_before_provider_execution(tmp_path):
    runtime, _, env, agent = isolated(tmp_path)
    tool = runtime / 'config/opencode/tools/lean_review.ts'
    tool.write_text('foreign')
    with pytest.raises(CheckError, match='runtime bytes'):
        check(ROOT, runtime, env, {}, agent, 'strict')


def test_opencode_deny_by_default():
    for depth in ('lite', 'strict'):
        front = yaml.safe_load((ROOT / f'assets/platforms/opencode/spec-reviewer-{depth}.md').read_text().split('---')[1])
        permissions = front['permission']
        assert permissions['*'] == 'deny'
        assert all(permissions[k] == 'allow' for k in ALLOWED)
        assert all(permissions[k] == 'deny' for k in ('read', 'glob', 'grep', 'bash', 'task', 'edit', 'webfetch', 'websearch'))
        assert permissions['external_directory']['*'] == 'deny'


def test_artifact_mismatch_and_unknown_runtime_fail_closed(tmp_path, monkeypatch):
    import subprocess
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    artifact = tmp_path / 'diff.patch'
    artifact.write_text('exact diff')
    args = SimpleNamespace(repo=tmp_path, artifact=artifact, sha256='0' * 64,
                           base='0' * 40, target='worktree', runtime_adapter='crush', current_model='model',
                           model=None, depth='lite', resume=None)
    with pytest.raises(launch.Blocked, match='SHA-256 mismatch'):
        launch.review(args)
    args.sha256 = hashlib.sha256(artifact.read_bytes()).hexdigest()
    monkeypatch.setenv('LEAN_REVIEW_RUNTIME_ADAPTER', 'crush')
    monkeypatch.setenv('LEAN_REVIEW_CURRENT_MODEL', 'model')
    with pytest.raises(launch.Blocked, match='runtime adapter'):
        launch.review(args)
    assert artifact.read_text() == 'exact diff'


def test_normalize_target_accepts_only_worktree_or_full_immutable_sha():
    for size in (40, 64):
        sha = 'a' * size
        assert launch.normalize_target(sha) == f'commit:{sha}'
        assert launch.normalize_target(f'commit:{sha}') == f'commit:{sha}'
    assert launch.normalize_target('worktree') == 'worktree'
    for target in ('a' * 39, 'a' * 63, 'main', 'v1.0', 'HEAD', 'refs/heads/main',
                   'commit:' + 'A' * 40, 'not-a-target'):
        with pytest.raises(launch.Blocked, match='target'):
            launch.normalize_target(target)


def test_review_normalizes_bare_target_in_packet_and_result(tmp_path, monkeypatch):
    import subprocess
    repo = tmp_path / 'repo'
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    artifact = repo / 'diff.patch'
    artifact.write_text('exact reviewed bytes')
    target = 'a' * 40
    identity = {'reviewer_sha': 'b' * 40, 'skill_identity': 'c' * 64}
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(launch.shutil, 'which', lambda _: '/mock/claude')
    monkeypatch.setattr(launch, 'reviewer_identity', lambda: identity)
    monkeypatch.setenv('LEAN_REVIEW_RUNTIME_ADAPTER', 'claude')
    monkeypatch.setenv('LEAN_REVIEW_CURRENT_MODEL', 'claude-model')

    def run(_argv, _runtime, _env, prompt, _stem):
        assert f'target:commit:{target}' in prompt
        return [
            {'type': 'system', 'subtype': 'init', 'tools': ['Read', 'Grep', 'Glob'],
             'mcp_servers': [], 'model': 'claude-model'},
            {'type': 'result', 'is_error': False, 'result': 'PASS', 'session_id': 'session'},
        ]

    monkeypatch.setattr(launch, 'run_process', run)
    args = SimpleNamespace(repo=repo, artifact=artifact,
                           sha256=hashlib.sha256(artifact.read_bytes()).hexdigest(),
                           base='d' * 40, target=target, model=None, depth='lite', resume=None,
                           goal='test', requirements='test', task_paths='diff.patch', evidence='test')
    result = launch.review(args)
    assert result['target'] == f'commit:{target}'
    assert json.loads((Path(result['runtime']) / 'session.json').read_text())['target'] == result['target']


def test_v2_prepare_normalizes_bare_target_in_packet_and_result(tmp_path, monkeypatch):
    import subprocess
    repo = tmp_path / 'repo'
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    artifact = repo / 'diff.patch'
    artifact.write_text('exact reviewed bytes')
    target = 'e' * 64
    identity = {'reviewer_sha': 'b' * 40, 'skill_identity': 'c' * 64}
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setenv('LEAN_REVIEW_RUNTIME_ADAPTER', 'opencode')
    monkeypatch.setenv('LEAN_REVIEW_CURRENT_MODEL', 'vendor/model')
    monkeypatch.setattr(launch, 'reviewer_identity', lambda: identity)
    args = SimpleNamespace(repo=repo, artifact=artifact,
                           sha256=hashlib.sha256(artifact.read_bytes()).hexdigest(),
                           base='d' * 40, target=target, model=None, depth='strict', resume=None,
                           goal='test', requirements='test', task_paths='diff.patch', evidence='test')
    prepared = launch.v2_prepare(args)
    canonical_target = f'commit:{target}'
    assert prepared['target'] == canonical_target
    assert f'target:{canonical_target}' in prepared['packet']
    assert json.loads((Path(prepared['runtime']) / 'pending.json').read_text())['target'] == canonical_target
    result = launch.v2_finish(Path(prepared['runtime']), {'session': 'ses-reviewer', 'verdict': 'PASS', **identity})
    assert result['target'] == canonical_target


def test_both_review_entrypoints_reject_ambiguous_targets_before_runtime(tmp_path, monkeypatch):
    import subprocess
    repo = tmp_path / 'repo'
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    artifact = repo / 'diff.patch'
    artifact.write_text('exact reviewed bytes')
    monkeypatch.setattr(launch, 'run_process', lambda *args: pytest.fail('unexpected reviewer call'))
    for target in ('abc1234', 'main', 'v1.0', 'HEAD', 'refs/heads/main', 'broken'):
        args = SimpleNamespace(repo=repo, artifact=artifact,
                               sha256=hashlib.sha256(artifact.read_bytes()).hexdigest(),
                               base='d' * 40, target=target, model=None, depth='lite', resume=None,
                               goal='test', requirements='test', task_paths='diff.patch', evidence='test')
        for entrypoint in (launch.review, launch.v2_prepare):
            with pytest.raises(launch.Blocked, match='target'):
                entrypoint(args)


def test_codex_effective_writable_session_rejected(tmp_path):
    path = tmp_path / 'codex/sessions/run.jsonl'
    path.parent.mkdir(parents=True)
    events = [{'type': 'thread.started', 'thread_id': 'id'},
              {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': codex_outcome_text()}}]
    path.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'id'}}) + '\n'
                    + json.dumps({'type': 'turn_context', 'payload': {
                        'sandbox_policy': {'type': 'danger-full-access'}, 'approval_policy': 'never'}}))
    with pytest.raises(launch.Blocked, match='effective session'):
        launch.codex_result(events, tmp_path)


def test_codex_structured_verdict_and_prompt_use_six_field_findings():
    template = ('F<n> | Critical|Important | path::symbol | violated contract item | evidence | '
                'smallest required correction')
    for depth in ('lite', 'strict'):
        prompt = (ROOT / f'assets/platforms/codex/spec-reviewer-{depth}.toml').read_text()
        lines = prompt.splitlines()
        assert any(line.strip() == template and line.count(' | ') == 5 for line in lines)
        assert "Preserve each unresolved finding's original F<n> identifier" in prompt

    assert launch.codex_review_outcome(codex_outcome_text())[0] == 'PASS'
    assert launch.codex_review_outcome(codex_outcome_text(
        'NEEDS_EVIDENCE', needs_evidence=['show exact SHA']))[0] == 'NEEDS_EVIDENCE | show exact SHA'
    finding = 'F1 | Important | adapters/runtime.py::review | contract | evidence | correction'
    assert launch.codex_review_outcome(codex_outcome_text('FINDING', findings=[finding]))[0] == finding
    resumed_findings = [finding, finding.replace('F1 |', 'F2 |'), finding.replace('F1 |', 'F5 |')]
    assert launch.codex_review_outcome(
        codex_outcome_text('FINDING', findings=resumed_findings))[1]['findings'] == resumed_findings
    five_field_finding = 'F1 | Important | adapters/runtime.py::review | contract | evidence'
    for raw in (
        'PASS — explanation',
        codex_outcome_text('PASS', findings=[finding]),
        codex_outcome_text('NEEDS_EVIDENCE'),
        codex_outcome_text('NEEDS_EVIDENCE', needs_evidence=['line one\nline two']),
        codex_outcome_text('FINDING', findings=['not canonical']),
        codex_outcome_text('FINDING', findings=[five_field_finding]),
        codex_outcome_text('FINDING', findings=[finding, finding]),
        codex_outcome_text('FINDING', findings=[finding.replace('F1 |', 'F0 |')]),
        codex_outcome_text('FINDING', findings=[finding.replace('F1 |', 'Fone |')]),
        codex_outcome_text('FINDING', findings=['F1 | Important |  |  |  | ']),
        codex_outcome_text('FINDING', findings=['F1 | Important | adapters/runtime.py | contract | evidence | correction']),
        codex_outcome_text('FINDING', findings=['F1 | Important | adapters/runtime.py::review | contract | evidence | correction | extra']),
        codex_outcome_text('FINDING', findings=['F1 | Important | adapters/runtime.py::review | contract | evidence\nsecond line | correction']),
        codex_outcome_text('FINDING', findings=[' F1 | Important | adapters/runtime.py::review | contract | evidence | correction ']),
        json.dumps({'verdict': 'PASS', 'summary': 'ok', 'needs_evidence': []}),
        '{"verdict":"FINDING","verdict":"PASS","summary":"ok","needs_evidence":[],"findings":[]}',
    ):
        with pytest.raises(launch.Blocked):
            launch.codex_review_outcome(raw)


def test_opencode_trailing_external_allow_is_rejected(tmp_path):
    runtime, _, env, agent = isolated(tmp_path)
    agent['permission'].append({'permission': 'external_directory', 'pattern': '/cache/*', 'action': 'allow'})
    with pytest.raises(CheckError, match='external-directory'):
        check(ROOT, runtime, env, {}, agent, 'strict')


def test_installer_cannot_write_into_project_through_global_parent_link(tmp_path):
    home = tmp_path / 'home'
    project = tmp_path / 'project'
    home.mkdir()
    project.mkdir()
    (home / '.agents').symlink_to(project)
    with pytest.raises(ValueError, match='symlinked config parent'):
        install.install(ROOT, home, [])
    assert list(project.iterdir()) == []
    assert not install.doctor(ROOT, home, [])['ok']


def test_uninstall_preflights_parents_and_preserves_matching_project_links(tmp_path):
    home = tmp_path / 'home'
    project = tmp_path / 'project'
    install.install(ROOT, home, [])
    skill = home / '.agents/skills/lean-code-review'
    skill.unlink()
    (home / '.agents/skills').rmdir()
    (home / '.agents').rmdir()
    (project / 'skills').mkdir(parents=True)
    (home / '.agents').symlink_to(project)
    matching = project / 'skills/lean-code-review'
    matching.symlink_to(ROOT)
    with pytest.raises(ValueError, match='symlinked config parent'):
        install.uninstall(ROOT, home)
    assert matching.is_symlink()
    assert (home / '.local/bin/lean-review').is_symlink()


def test_runtime_usage_passthrough_and_session_aggregation(tmp_path, monkeypatch):
    import subprocess
    identity = {'reviewer_sha': 'a' * 40, 'skill_identity': 'b' * 64}
    monkeypatch.setattr(launch, 'reviewer_identity', lambda: identity)
    # Counter shapes captured from actual CLI events, without prompts or payloads.
    codex = {'type': 'turn.completed', 'usage': {
        'input_tokens': 161537, 'cached_input_tokens': 114176, 'output_tokens': 3676}}
    log = tmp_path / 'review-1.jsonl'
    for runtime_adapter, event, expected in (
        ('codex', codex, (161537, 114176, 3676)),
        ('opencode', {'type': 'step_finish', 'part': {'tokens': {
            'input': 1187, 'output': 202, 'reasoning': 60,
            'cache': {'write': 0, 'read': 0}}}}, (1187, 0, 202)),
        ('claude', {'type': 'result', 'usage': {
            'input_tokens': 0, 'cache_read_input_tokens': 0, 'output_tokens': 0}}, (0, 0, 0)),
    ):
        log.write_text(json.dumps(event) + '\n')
        assert launch.session_usage(tmp_path, runtime_adapter) == dict(
            zip(('calls', 'input_tokens', 'cached_input_tokens', 'output_tokens'), (1, *expected)))
    log.unlink()

    repo = tmp_path / 'repo'
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    artifact = repo / 'diff.patch'
    artifact.write_text('exact reviewed bytes')
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(launch.shutil, 'which', lambda _: '/mock/codex')
    monkeypatch.setenv('LEAN_REVIEW_RUNTIME_ADAPTER', 'codex')
    monkeypatch.setenv('LEAN_REVIEW_CURRENT_MODEL', 'caller-model')
    parent_sessions = tmp_path / '.codex/sessions'
    parent_sessions.mkdir(parents=True)
    monkeypatch.setenv('CODEX_THREAD_ID', 'parent-thread')
    (parent_sessions / 'parent.jsonl').write_text(
        json.dumps({'type': 'session_meta', 'payload': {'id': 'parent-thread'}}) + '\n'
        + json.dumps({'type': 'turn_context', 'payload': {
            'model': 'caller-model', 'effort': 'medium'}}) + '\n')
    events = [{'type': 'thread.started', 'thread_id': 'same-session'},
              {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': codex_outcome_text()}}, codex]

    observation = {'model': 'caller-model', 'effort': 'medium'}
    calls = []

    def run(argv, runtime, env, prompt, stem):
        assert 'model="caller-model"' in argv
        assert 'sandbox_mode="read-only"' in argv and 'approval_policy="never"' in argv
        schema = Path(argv[argv.index('--output-schema') + 1])
        assert json.loads(schema.read_text()) == launch.CODEX_REVIEW_OUTCOME_SCHEMA
        context = runtime / 'codex/sessions/run.jsonl'
        context.parent.mkdir(parents=True, exist_ok=True)
        new_session = not context.exists()
        with context.open('a') as stream:
            if new_session:
                stream.write(json.dumps({'type': 'session_meta', 'payload': {'id': 'same-session'}}) + '\n')
            stream.write(json.dumps({'type': 'turn_context', 'payload': {
                'sandbox_policy': {'type': 'read-only'}, 'approval_policy': 'never', **observation}}) + '\n')
        (runtime / f'{stem}.jsonl').write_text('\n'.join(map(json.dumps, events)))
        calls.append(argv)
        return events

    monkeypatch.setattr(launch, 'run_process', run)
    args = SimpleNamespace(repo=repo, artifact=artifact,
                           sha256=hashlib.sha256(artifact.read_bytes()).hexdigest(),
                           base='0' * 40, target='worktree',
                           model=None,
                           depth='lite',
                           resume=None, goal='test', requirements='test', task_paths='diff.patch', evidence='test')
    first = launch.review(args)
    assert first['reviewer_sha'] == launch.reviewer_identity()['reviewer_sha']
    assert re.fullmatch(r'[0-9a-f]{40}', first['reviewer_sha'])
    assert first['usage'] == {'calls': 1, **codex['usage']}
    assert first['review_outcome']['verdict'] == 'PASS'
    assert first['model'] == 'caller-model' and first['reasoning_effort'] == 'medium'
    assert first['observed'] == {'model': 'caller-model', 'reasoning_effort': 'medium'}
    args.resume = Path(first['runtime'])
    state_file = args.resume / 'session.json'
    saved = json.loads(state_file.read_text())
    identity = launch.reviewer_identity()
    monkeypatch.setattr(launch, 'reviewer_identity', lambda: {
        **identity, 'reviewer_sha': '0' * 40,
    })
    calls_before_change = len(calls)
    with pytest.raises(launch.Blocked, match='canonical reviewer bytes changed'):
        launch.review(args)
    assert len(calls) == calls_before_change
    monkeypatch.setattr(launch, 'reviewer_identity', lambda: identity)
    second = launch.review(args)
    assert second['runtime_adapter'] == 'codex' and second['model'] == first['model']
    assert second['observed'] == {'model': 'caller-model', 'reasoning_effort': 'medium'}

    assert second['session'] == first['session'] and second['sha256'] == args.sha256
    assert second['usage'] == {key: value * 2 for key, value in first['usage'].items()}
    observation['model'] = 'drifted-model'
    with pytest.raises(launch.Blocked, match='differs from requested model'):
        launch.review(args)
    observation['model'] = 'caller-model'
    events.pop()  # Unknown counters must not turn into zero or a partial session sum.
    assert 'usage' not in launch.review(args)
    (args.resume / 'review-1.jsonl').write_bytes(b'\xff')
    result = launch.review(args)
    assert result['verdict'] == 'PASS' and 'usage' not in result

    # An explicit model mismatch fails before any additional runtime call.
    monkeypatch.setattr(launch, 'run_process', lambda *a: pytest.fail('unexpected backend call'))
    for model in ('another-model',):
        args.model = model
        with pytest.raises(launch.Blocked, match='retain model'):
            launch.review(args)
    args.model = None
    legacy = {**saved}
    legacy['backend'] = legacy.pop('runtime_adapter')
    state_file.write_text(json.dumps(legacy))
    with pytest.raises(launch.Blocked, match='legacy/incomplete'):
        launch.review(args)
    state_file.write_text(json.dumps(saved))
    for key in ('model', 'reasoning_effort'):
        legacy = dict(saved)
        legacy.pop(key)
        state_file.write_text(json.dumps(legacy))
        with pytest.raises(launch.Blocked, match='legacy/incomplete'):
            launch.review(args)
    state_file.write_text(json.dumps({**saved, 'model': None}))
    with pytest.raises(launch.Blocked, match='model must'):
        launch.review(args)
    state_file.write_text(json.dumps({**saved, 'reasoning_effort': 'low'}))
    with pytest.raises(launch.Blocked, match='reasoning effort'):
        launch.review(args)


def test_caller_context_and_depth(tmp_path):
    for depth, effort in (('lite', 'low'), ('strict', 'high')):
        assert launch.resolve_runtime(ROOT, depth, 'opencode', 'vendor/gpt-5.6-astra') == {
            'runtime_adapter': 'opencode', 'model': 'vendor/gpt-5.6-astra', 'reasoning_effort': effort}
    assert launch.resolve_runtime(ROOT, 'lite', 'opencode', 'vendor/gpt-5.6-astra',
                                  'vendor/model-b')['model'] == 'vendor/model-b'
    assert launch.resolve_runtime(ROOT, 'lite', 'opencode', 'vendor/gpt-5.6-astra',
                                  'other/model-b')['model'] == 'other/model-b'
    assert launch.resolve_runtime(ROOT, 'strict', 'claude', 'current-model') == {
        'runtime_adapter': 'claude', 'model': 'current-model', 'reasoning_effort': None}
    assert launch.resolve_runtime(ROOT, 'strict', 'claude', 'current-model', 'override') == {
        'runtime_adapter': 'claude', 'model': 'override', 'reasoning_effort': None}
    with pytest.raises(launch.Blocked, match='provider/model'):
        launch.resolve_runtime(ROOT, 'lite', 'opencode', 'bare-model')
    with pytest.raises(launch.Blocked, match='current runtime/model'):
        launch.resolve_runtime(ROOT, 'lite', 'opencode', None)
    assert launch.resolve_runtime(ROOT, 'lite', 'codex', 'gpt-5.6-astra') == {
        'runtime_adapter': 'codex', 'model': 'gpt-5.6-astra', 'reasoning_effort': 'medium'}


def test_claude_legacy_resume_keeps_compatibility(tmp_path, monkeypatch):
    import subprocess
    identity = {'reviewer_sha': 'a' * 40, 'skill_identity': 'b' * 64}
    monkeypatch.setattr(launch, 'reviewer_identity', lambda: identity)

    repo = tmp_path / 'repo'
    repo.mkdir()
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    artifact = repo / 'diff.patch'
    artifact.write_text('exact reviewed bytes')
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(launch.shutil, 'which', lambda _: '/mock/claude')
    runtime = tmp_path / '.cache/lean-code-review/review-legacy'
    runtime.mkdir(parents=True, mode=0o700)
    (runtime / 'session.json').write_text(json.dumps({
        'backend': 'claude', 'model': 'claude-model', 'reasoning_effort': None,
        'depth': 'lite', 'repo': str(repo), 'session': 'same-session',
        **launch.reviewer_identity(),
    }))

    def run(argv, *_args):
        assert argv[0] == 'claude' and '--resume' in argv
        return [
            {'type': 'system', 'subtype': 'init', 'tools': ['Read', 'Grep', 'Glob'],
             'mcp_servers': [], 'model': 'claude-model'},
            {'type': 'result', 'is_error': False, 'result': 'PASS',
             'session_id': 'same-session'},
        ]

    monkeypatch.setattr(launch, 'run_process', run)
    args = SimpleNamespace(repo=repo, artifact=artifact,
                           sha256=hashlib.sha256(artifact.read_bytes()).hexdigest(),
                           base='0' * 40, target='worktree', model=None,
                           depth='lite', resume=runtime, goal='test', requirements='test',
                           task_paths='diff.patch', evidence='test')
    result = launch.review(args)
    assert result['runtime_adapter'] == 'claude'
    assert result['reviewer_sha'] == launch.reviewer_identity()['reviewer_sha']


def test_codex_binds_observed_model_and_rejects_missing_or_mismatched(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setattr(launch, 'reviewer_identity', lambda: {
        'reviewer_sha': 'a' * 40, 'skill_identity': 'b' * 64,
    })

    repo = tmp_path / 'repo'
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    artifact = repo / 'diff.patch'
    artifact.write_text('exact reviewed bytes')
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(launch.shutil, 'which', lambda _: '/mock/codex')
    monkeypatch.setenv('LEAN_REVIEW_RUNTIME_ADAPTER', 'codex')
    monkeypatch.delenv('LEAN_REVIEW_CURRENT_MODEL', raising=False)
    parent_sessions = tmp_path / '.codex/sessions'
    parent_sessions.mkdir(parents=True)
    monkeypatch.delenv('CODEX_HOME', raising=False)
    thread_id = 'current-parent-thread'
    monkeypatch.setenv('CODEX_THREAD_ID', thread_id)
    observed_model = ['model-a']
    requested_model = ['model-a']
    finding = 'F1 | Important | adapters/runtime.py::review | contract | evidence | correction'
    remaining = [finding.replace('F1 |', f'F{number} |') for number in (2, 3)]
    outcome_text = codex_outcome_text('FINDING', findings=[finding, *remaining])
    calls = []
    args = SimpleNamespace(repo=repo, artifact=artifact,
                           sha256=hashlib.sha256(artifact.read_bytes()).hexdigest(),
                           base='0' * 40, target='worktree', model=None, depth='lite', resume=None,
                           goal='test', requirements='test', task_paths='diff.patch', evidence='test')

    def run(argv, runtime, env, prompt, stem):
        model_options = [arg for arg in argv if arg.startswith('model=')]
        assert model_options == [f'model={json.dumps(requested_model[0])}']
        calls.append(argv)
        context = runtime / 'codex/sessions/run.jsonl'
        context.parent.mkdir(parents=True, exist_ok=True)
        payload = {'sandbox_policy': {'type': 'read-only'}, 'approval_policy': 'never'}
        if observed_model[0] is not None:
            payload['model'] = observed_model[0]
        turn = json.dumps({'type': 'turn_context', 'payload': payload}) + '\n'
        if 'resume' in argv:
            with context.open('a') as stream:
                stream.write(turn)
        else:
            context.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'session'}})
                               + '\n' + turn)
        events = [{'type': 'thread.started', 'thread_id': 'session'},
                  {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': outcome_text}}]
        (runtime / f'{stem}.jsonl').write_text('\n'.join(map(json.dumps, events)))
        return events

    monkeypatch.setattr(launch, 'run_process', run)
    monkeypatch.delenv('CODEX_THREAD_ID')
    with pytest.raises(launch.Blocked, match='parent thread identity'):
        launch.review(args)

    monkeypatch.setenv('CODEX_THREAD_ID', thread_id)
    with pytest.raises(launch.Blocked, match='one matching session'):
        launch.review(args)
    for name in ('one.jsonl', 'two.jsonl'):
        (parent_sessions / name).write_text(
            json.dumps({'type': 'session_meta', 'payload': {'id': thread_id}}) + '\n'
            + json.dumps({'type': 'turn_context', 'payload': {'model': 'model-a', 'effort': 'high'}}) + '\n')
    with pytest.raises(launch.Blocked, match='one matching session'):
        launch.review(args)
    (parent_sessions / 'two.jsonl').unlink()

    # A later unrelated rollout cannot override the current thread's exact binding.
    (parent_sessions / 'other.jsonl').write_text(
        json.dumps({'type': 'session_meta', 'payload': {'id': 'other-thread'}}) + '\n'
        + json.dumps({'type': 'turn_context', 'payload': {'model': 'model-z'}}) + '\n')
    parent_file = parent_sessions / 'one.jsonl'
    parent_file.write_text(
        json.dumps({'type': 'session_meta', 'payload': {'id': thread_id}}) + '\n'
        + json.dumps({'type': 'turn_context', 'payload': {'model': 'old-model', 'effort': 'low'}}) + '\n'
        + json.dumps({'type': 'turn_context', 'payload': {'model': 'model-a', 'effort': 'high'}}) + '\n')
    monkeypatch.setenv('LEAN_REVIEW_CURRENT_MODEL', 'stale-caller-model')
    with pytest.raises(launch.Blocked, match='differs from requested model'):
        observed_model[0] = 'model-b'
        launch.review(args)
    observed_model[0] = 'model-a'
    result = launch.review(args)
    assert result['model'] == 'model-a' and result['observed']['model'] == 'model-a'

    # Resume keeps the saved model even when the exact parent rollout later changes.
    parent_file.write_text(
        json.dumps({'type': 'session_meta', 'payload': {'id': thread_id}}) + '\n'
        + json.dumps({'type': 'turn_context', 'payload': {'model': 'model-b', 'effort': 'high'}}) + '\n')
    args.resume = Path(result['runtime'])
    outcome_text = codex_outcome_text('FINDING', findings=remaining)
    resumed = launch.review(args)
    assert resumed['model'] == 'model-a' and resumed['session'] == result['session']
    assert resumed['verdict'] == '\n'.join(remaining)
    assert resumed['review_outcome']['verdict'] == 'FINDING'
    assert resumed['review_outcome']['findings'] == remaining
    assert calls[0].count('resume') == calls[1].count('resume') == 0
    assert calls[2][calls[2].index('resume') + 1] == 'session'
    assert 'model="model-a"' in calls[2]

    # Explicit override wins and remains fail-closed on an observed mismatch.
    args.resume = None
    outcome_text = codex_outcome_text()
    monkeypatch.delenv('CODEX_THREAD_ID')
    args.model = 'model-b'
    requested_model[0] = 'model-b'
    observed_model[0] = 'model-a'
    with pytest.raises(launch.Blocked, match='differs from requested model'):
        launch.review(args)
    observed_model[0] = 'model-b'
    result = launch.review(args)
    assert result['model'] == 'model-b'


def test_codex_result_uses_exact_matching_session(tmp_path):
    sessions = tmp_path / 'codex/sessions'
    sessions.mkdir(parents=True)
    events = [{'type': 'thread.started', 'thread_id': 'current-thread'},
              {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': codex_outcome_text()}}]
    matching = sessions / 'matching.jsonl'
    unrelated = sessions / 'unrelated.jsonl'
    old = json.dumps({'type': 'turn_context', 'payload': {
        'model': 'old-model', 'sandbox_policy': {'type': 'read-only'}, 'approval_policy': 'never'}})
    new = json.dumps({'type': 'turn_context', 'payload': {
        'model': 'new-model', 'sandbox_policy': {'type': 'read-only'}, 'approval_policy': 'never'}})
    matching.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'current-thread'}})
                        + '\n' + old + '\n'
                        + json.dumps({'type': 'session_meta', 'payload': {'id': 'stale-thread'}}) + '\n')
    unrelated.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'unrelated-thread'}})
                         + '\n')
    snapshot = matching, matching.stat().st_size
    with pytest.raises(launch.Blocked, match='no current turn context'):
        launch.codex_result(events, tmp_path, snapshot)
    with matching.open('a') as stream:
        stream.write(new + '\n')
    with unrelated.open('a') as stream:
        stream.write(json.dumps({'type': 'turn_context', 'payload': {
            'model': 'unrelated-model', 'sandbox_policy': {'type': 'read-only'}, 'approval_policy': 'never'}}) + '\n')
    assert launch.codex_result(events, tmp_path, snapshot)[2]['model'] == 'new-model'

    def session_root(name, filenames):
        root = tmp_path / name / 'codex/sessions'
        root.mkdir(parents=True)
        for filename in filenames:
            (root / filename).write_text(json.dumps({
                'type': 'session_meta', 'payload': {'id': 'current-thread'}}) + '\n')
        return root

    empty = session_root('empty', ('other.jsonl',))
    (empty / 'other.jsonl').write_text(json.dumps({
        'type': 'session_meta', 'payload': {'id': 'other-thread'}}) + '\n')
    with pytest.raises(launch.Blocked, match='one matching session'):
        launch.codex_result(events, empty.parent.parent)

    duplicate = session_root('duplicate', ('one.jsonl', 'two.jsonl'))
    with pytest.raises(launch.Blocked, match='one matching session'):
        launch.codex_result(events, duplicate.parent.parent)

    replacement = session_root('replacement', ('run.jsonl',)) / 'run.jsonl'
    replacement.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'current-thread'}})
                           + '\n' + old + '\n')
    replacement_snapshot = replacement, replacement.stat().st_size
    swapped = replacement.with_name('swapped.jsonl')
    swapped.write_text(replacement.read_text() + new + '\n')
    swapped.replace(replacement)
    assert launch.codex_result(events, replacement.parent.parent.parent, replacement_snapshot)[2]['model'] == 'new-model'

    renamed = session_root('renamed', ('run.jsonl',)) / 'run.jsonl'
    renamed.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'current-thread'}})
                       + '\n' + old + '\n')
    renamed_snapshot = renamed, renamed.stat().st_size
    renamed.rename(renamed.with_name('moved.jsonl'))
    with pytest.raises(launch.Blocked, match='no current turn context'):
        launch.codex_result(events, renamed.parent.parent.parent, renamed_snapshot)

    truncated = session_root('truncated', ('run.jsonl',)) / 'run.jsonl'
    truncated.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'current-thread'}})
                         + '\n' + old + '\n')
    truncated_snapshot = truncated, truncated.stat().st_size
    truncated.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'current-thread'}}) + '\n')
    with pytest.raises(launch.Blocked, match='no current turn context'):
        launch.codex_result(events, truncated.parent.parent.parent, truncated_snapshot)

    late = session_root('late', ('run.jsonl',)) / 'run.jsonl'
    late.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': 'other-thread'}})
                    + '\n' + json.dumps({'type': 'session_meta', 'payload': {'id': 'current-thread'}})
                    + '\n' + new + '\n')
    with pytest.raises(launch.Blocked, match='one matching session'):
        launch.codex_result(events, late.parent.parent.parent)


def test_opencode_without_current_model_blocks_before_runtime_call(tmp_path, monkeypatch):
    import subprocess
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    artifact = tmp_path / 'diff.patch'
    artifact.write_text('exact reviewed bytes')
    monkeypatch.setattr(launch.shutil, 'which', lambda _: pytest.fail('runtime lookup must not happen'))
    monkeypatch.setattr(launch, 'run_process', lambda *args: pytest.fail('unexpected runtime call'))
    monkeypatch.setenv('LEAN_REVIEW_RUNTIME_ADAPTER', 'opencode')
    monkeypatch.delenv('LEAN_REVIEW_CURRENT_MODEL', raising=False)
    args = SimpleNamespace(repo=tmp_path, artifact=artifact,
                           sha256=hashlib.sha256(artifact.read_bytes()).hexdigest(),
                           base='0' * 40, target='worktree', runtime_adapter='opencode',
                           current_model=None, model=None, depth='strict', resume=None,
                           goal='test', requirements='test', task_paths='diff.patch', evidence='test')
    with pytest.raises(launch.Blocked, match='current runtime/model'):
        launch.review(args)


def test_opencode_current_model_preserves_existing_isolation(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setattr(launch, 'reviewer_identity', lambda: {
        'reviewer_sha': 'a' * 40, 'skill_identity': 'b' * 64,
    })
    _, repo, _, agent = isolated(tmp_path)
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    artifact = repo / 'diff.patch'
    artifact.write_text('exact reviewed bytes')
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(launch.shutil, 'which', lambda b: f'/mock/{b}')
    v1_cli = tmp_path / 'opencode-v1'
    v1_cli.write_text('#!/bin/sh\nprintf "opencode v1.18.32\\n"\n')
    v1_cli.chmod(0o700)
    monkeypatch.setenv('LEAN_REVIEW_OPENCODE_CLI', str(v1_cli))
    monkeypatch.setenv('LEAN_REVIEW_OPENCODE_VERSION', '1.18.32')
    monkeypatch.setenv('LEAN_REVIEW_RUNTIME_ADAPTER', 'opencode')
    monkeypatch.setenv('LEAN_REVIEW_CURRENT_MODEL', 'vendor/model-a')
    original_run = subprocess.run

    def source_config(argv, *args, **kwargs):
        if argv[:3] == [str(v1_cli), 'debug', 'config']:
            return SimpleNamespace(stdout=json.dumps({'provider': {
                'vendor': {'npm': '@ai-sdk/openai-compatible',
                           'options': {'baseURL': 'https://provider.example/v1'},
                           'models': {'model-a': {'name': 'Model'}}}}}))
        return original_run(argv, *args, **kwargs)

    monkeypatch.setattr(launch.subprocess, 'run', source_config)
    # Only the external CLI debug response is substituted; the real checker runs.
    monkeypatch.setattr(launch, 'check', lambda root, runtime, env, depth, model=None:
                        check(root, runtime, env, {}, agent, depth, model))
    calls = []

    def run(argv, runtime, env, prompt, stem):
        assert argv[0] == str(v1_cli)
        assert argv[argv.index('--model') + 1] == 'vendor/model-a'
        assert argv[argv.index('--agent') + 1] == 'spec-reviewer-strict'
        assert '--pure' in argv and env['HOME'] == str(runtime / 'home')
        assert ('--session' in argv) == bool(calls)
        calls.append(argv)
        return [{'type': 'text', 'sessionID': 'same-session', 'part': {'text': 'PASS'}}]

    monkeypatch.setattr(launch, 'run_process', run)
    args = SimpleNamespace(repo=repo, artifact=artifact,
                           sha256=hashlib.sha256(artifact.read_bytes()).hexdigest(),
                           base='0' * 40, target='worktree', model=None,
                           depth='strict', resume=None, goal='test', requirements='test',
                           task_paths='diff.patch', evidence='test')
    first = launch.review(args)
    assert first['reviewer_sha'] == 'a' * 40
    args.resume, args.model = Path(first['runtime']), None
    second = launch.review(args)
    assert len(calls) == 2 and second['session'] == first['session']
    assert second['model'] == first['model'] and second['reasoning_effort'] == 'high'
    assert second['observed'] == {'model': None, 'reasoning_effort': None}
