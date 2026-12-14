"""Read-only upstream comparisons. --no-fetch skips git fetch, not live queries."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import quote

SKILL = Path(__file__).resolve().parents[1]
REPO = SKILL.parents[2]
WS = Path(os.environ.get('WAYDROID_A17_WS', REPO.parent))
WN = WS / 'nvidia/waydroid-nvidia'
INTEGRATION = 'Shiro836/waydroid-nvidia'
DRIVER = 'Shiro836/nvidia-prolapse'
BASES = SKILL.parent / 'waydroid-a17-build/references/patch-bases.md'
INSTALL = REPO / 'aur/waydroid-a17-nvidia-bin/waydroid-a17-nvidia.install'
SHA = r'[0-9a-f]{40}'
VERSION = r'\d+(?:\.\d+)+'
ERRORS = (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.TimeoutExpired)


def run(*args):
    result = subprocess.run(args, capture_output=True, text=True, timeout=45,
                            env={**os.environ, 'LC_ALL': 'C', 'GIT_TERMINAL_PROMPT': '0'})
    if result.returncode:
        raise ValueError(f'{args[0]}: {result.stderr.strip() or result.returncode}')
    return result.stdout.strip()


def git(path, *args):
    return run('git', '-C', path, *args)


def api(path):
    return json.loads(run('gh', 'api', f'repos/{path}'))


def content(repo, commit, path):
    return run('gh', 'api', '-H', 'Accept: application/vnd.github.raw+json',
               f'repos/{repo}/contents/{path}?ref={commit}')


def get_json(url):
    return json.loads(run('curl', '-fsSL', url).removeprefix(")]}'\n"))


def one(pattern, text):
    matches = re.findall(pattern, text, re.M)
    if len(matches) != 1:
        raise ValueError(f'期望一个匹配项，实际 {len(matches)}：{pattern}')
    return matches[0]


def sha(value):
    if not re.fullmatch(SHA, value):
        raise ValueError(f'无效提交号：{value}')
    return value


def versions(text):
    # MEASURED_VERSIONS is diagnostic evidence, not the runtime branch fallback.
    name, rows = one(r'\bstatic (VERSIONS|MEASURED_VERSIONS):[^\n]*= &\[\s*\n([\s\S]*?)^\];', text)
    table = {}
    for row in rows.splitlines():
        version, profile = one(rf'^\s*\("({VERSION})",\s*&(P\d+)\),\s*$', row)
        if version in table:
            raise ValueError(f'重复版本：{version}')
        table[version] = profile
    if not table:
        raise ValueError(f'{name} 为空')
    return name, table


def local_versions(builtin, data):
    header, _, body = data.partition(b'\n')
    if header != b'NVRM-MAP-1 ' + hashlib.sha256(body).hexdigest().encode():
        raise ValueError('abi.map 格式或摘要不匹配')
    if not body.endswith(b'\n'):
        raise ValueError('abi.map 为空或不完整')
    result = {v: f'内置 {profile}' for v, profile in builtin.items()}
    for line in body.decode('ascii').splitlines():
        version, anchor = one(rf'^({VERSION}) {SHA} ({VERSION}) [a-f0-9]{{64}}$', line)
        if version in result or anchor not in builtin:
            raise ValueError(f'abi.map 版本冲突或内置基准缺失：{line}')
        result[version] = f'外置 → {anchor} ({builtin[anchor]})'
    return result


@cache
def driver_table(commit):
    return versions(content(DRIVER, commit, 'rm/src/compat_data.rs'))


def comparison(ours, theirs):
    missing = sorted(theirs.keys() - ours.keys())
    extra = sorted(ours.keys() - theirs.keys())
    return f'上游独有：{" ".join(missing) or "无"}；本地独有：{" ".join(extra) or "无"}'


def driver(label, commit, ours, targets):
    print(f'{label} {DRIVER}@{commit}')
    name, table = driver_table(commit)
    print(f'  {name} 精确记录 {len(table)} 项（档案号仅表内有效，不计推测匹配）')
    for version in sorted(targets | (table.keys() - ours.keys() if ours else set())):
        print(f'  {version}：{table.get(version, "无精确记录")}')
    if ours:
        print(' ', comparison(ours, table))


def pinned_driver(label, revision, ours, targets):
    commit = revision if re.fullmatch(SHA, revision) else sha(api(f'{INTEGRATION}/commits/{revision}')['sha'])
    ref = 'main' if revision == commit else revision
    print(f'{label} {INTEGRATION} {ref}@{commit}')
    pins = content(INTEGRATION, commit, 'vendor-image/pins.env')
    pin = one(rf'^NVIDIA_PROLAPSE_REF="\S+ ({SHA})"$', pins)
    driver(label, pin, ours, targets)


def compare_github(slug, base, head):
    commits = []
    while True:
        page = api(f'{slug}/compare/{base}...{head}?per_page=100&page={len(commits) // 100 + 1}')
        if page['status'] not in ('ahead', 'diverged') or not page['commits']:
            raise ValueError(f'不可比：{base}...{head} {page["status"]}')
        commits.extend(page['commits'])
        if len(commits) >= page['ahead_by']:
            break
    if len(commits) != page['ahead_by'] or commits[-1]['sha'] != head:
        raise ValueError('提交列表不完整')
    note = ''
    if page['status'] == 'diverged':
        note = (f'分叉，不可按快进比较：共同基点 {sha(page["merge_base_commit"]["sha"])}，'
                f'基线独有 {page["behind_by"]}，上游独有 {page["ahead_by"]}')
    return note, [(c['sha'], c['commit']['message'].splitlines()[0]) for c in commits if len(c['parents']) < 2]


def cache_state(local, live, date):
    status = '未核实' if not live else '一致' if live == local else '已过期'
    return f'origin/main 缓存 {local}（引用更新时间 {date or "未知"}；与线上比较：{status}）'


def integration(live):
    local = git(WN, 'rev-parse', 'origin/main')
    date = git(WN, 'reflog', '-1', '--format=%gD', '--date=iso', 'origin/main')
    print(cache_state(local, live, date))
    base = git(WN, 'merge-base', 'a17-local', 'origin/main')
    print(f'分叉点 {base}；尚未处理的提交（含文档与打包混合提交）：')
    picked = git(WN, 'log', '--format=%B', f'{base}..a17-local') + '\n' + git(
        WS / 'src/hardware/waydroid', 'log', '--format=%B', '--grep=cherry picked from commit', 'nvidia-a17')
    ignore = (SKILL / 'references/upstream-ignore.txt').read_text()
    prefixes = tuple(re.findall(r'^([0-9a-f]{7,40})\s', ignore, re.M))
    log = git(WN, 'log', '--reverse', '--no-merges', '--format=%H %s', f'{base}..origin/main')
    commits = [line.split(' ', 1) for line in log.splitlines()]
    if live and live != local:
        note, new = compare_github(INTEGRATION, local, live)
        if note:
            raise ValueError(f'{note}，请更新 origin/main')
        commits.extend(new)
    for commit, title in commits:
        if commit.startswith(prefixes) or f'cherry picked from commit {commit}' in picked:
            continue
        print(' ', commit, title)


def parse_bases(text):
    normal, security = [], []
    columns = None
    for line in text.splitlines():
        if not line.startswith('|'):
            continue
        fields = [part.strip(' `') for part in line.strip('|').split('|')]
        if fields[0] == '目录':
            columns = fields
        elif not re.fullmatch(r':?-+:?', fields[0]):
            if not columns or len(fields) != len(columns) or not all(fields):
                raise ValueError(f'无效基线行：{line}')
            row = dict(zip(columns, fields))
            if not re.fullmatch('[0-9a-f]{12,40}', row['基线']):
                raise ValueError(f'无效基线：{line}')
            if '上游' in row and '分支' in row:
                normal.append(row)
            elif len(columns) == 4:
                security.append(row)
            else:
                raise ValueError(f'未知表头：{columns}')
    if not normal or not security:
        raise ValueError('普通或系统安全基线表为空')
    return normal, security


def manifest_source(path):
    # repo's m/<manifest branch> records what was actually synced, even when
    # the manifest now describes an unbuilt security fork.
    ref = one(r'^refs/(.+)$', git(path, 'for-each-ref', '--format=%(symref)', 'refs/remotes/m'))
    if ref.startswith('tags/android-17.'):
        project = git(path, 'config', '--get', 'remote.aosp.projectname')
        if not project:
            raise ValueError('缺少 AOSP 项目名')
        return 'https://android.googlesource.com/' + project, 'AOSP'
    remote, branch = one(r'^remotes/([^/]+)/(.+)$', ref)
    url = git(path, 'remote', 'get-url', remote).removesuffix('.git')
    url = url.replace('https://mirrors.tuna.tsinghua.edu.cn/git/lineageOS/', 'https://github.com/')
    if not url.startswith('https://github.com/'):
        raise ValueError(f'未核实来源：{url}')
    return url, branch


def android_release(url):
    tags = run('git', 'ls-remote', '--tags', url, 'refs/tags/android-17*')
    refs = re.findall(rf'^({SHA})\s+refs/tags/(android-17\.0\.0_r(\d+))(\^\{{\}})?$', tags, re.M)
    if not refs:
        raise ValueError('缺少 Android 17 发布 tag')
    commit, tag, _, _ = max(refs, key=lambda r: (int(r[2]), bool(r[3])))
    return tag, commit


def compare_aosp(url, base, head):
    path = f'{url}/+log/{base}..{head}?format=JSON&n=100'
    page = get_json(path)
    if not page['log'] or page['log'][0]['commit'] != head:
        raise ValueError('无有效的 AOSP 比较结果')
    while True:
        for commit in page['log']:
            if len(commit['parents']) < 2:
                yield commit['commit'], commit['message'].splitlines()[0]
        if not page.get('next'):
            break
        page = get_json(path + '&s=' + quote(page['next']))


def baseline(row):
    path = WS / 'src' / row['树内路径']
    base = sha(git(path, 'rev-parse', '--verify', row['基线'] + '^{commit}'))
    if '上游' in row:
        url, branch = row['上游'], row['分支'].split('（')[0]
    else:
        url, branch = manifest_source(path)
    source = f'{url} {branch}'
    try:
        if branch == 'AOSP':
            branch, head = android_release(url)
        else:
            head = sha(run('git', 'ls-remote', '--exit-code', url, f'refs/heads/{branch}').split('\t')[0])
        result = f'{url} {branch} {head}'
        if head == base:
            return result + ' 一致'
        result += f'；基线 {base}'
        if url.startswith('https://github.com/'):
            # Soong's patch base already includes local Waydroid commits.
            synced = one(r'^refs/remotes/.+$', git(path, 'for-each-ref', '--format=%(symref)', 'refs/remotes/m'))
            anchor = git(path, 'merge-base', base, synced)
            if anchor != base:
                count = git(path, 'rev-list', '--count', f'{anchor}..{base}')
                result += f'；上游共同基点 {anchor}，基线另含 {count} 个提交'
            changes = []
            if anchor != head:
                note, changes = compare_github(url.removeprefix('https://github.com/'), anchor, head)
                if note:
                    result += '；' + note
        else:
            changes = compare_aosp(url, base, head)
        return result + ''.join(f'\n    {commit} {title}' for commit, title in changes)
    except ERRORS as error:
        raise ValueError(f'{source} 基线 {base}：{error}') from error


def atv():
    pin = one(r'releases/tag/(\d{8})', INSTALL.read_text())
    latest = one(r'^\d{8}$', api('WayDroid-ATV/waydroid-builds/releases/latest')['tag_name'])
    print(f'ATV system：钉选 {pin}，最新 {latest}，' + ('一致' if pin == latest else '不同，单独评估'))


def gerrit():
    change = get_json('https://review.lineageos.org/changes/509993?o=MESSAGES')
    print('LineageOS Gerrit 509993：', change['status'], change['updated'])
    for msg in change['messages'][-3:]:
        print(' ', msg['date'][:10], msg.get('author', {}).get('name', '?'), msg['message'].splitlines()[0][:100])


def nvidia_tag():
    tags = run('git', 'ls-remote', '--tags', 'https://github.com/NVIDIA/open-gpu-kernel-modules.git')
    return max(re.findall(rf'refs/tags/({VERSION})$', tags, re.M), key=lambda v: tuple(map(int, v.split('.'))))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--no-fetch', action='store_true')
    args = parser.parse_args()
    failed = False

    def check(label, fn, *args):
        nonlocal failed
        try:
            return fn(*args)
        except ERRORS as error:
            failed = True
            print(f'{label} 未核实：{error}')

    print('== NVIDIA 驱动与 nvrm 精确表')
    loaded = check('已加载', lambda: one(r'Kernel Module.*?\s([\d.]+)\s', Path('/proc/driver/nvidia/version').read_text()))
    package = check('extra', lambda: one(rf'^Version\s+:\s+(?:\d+:)?({VERSION})-', run('pacman', '-Si', 'extra/nvidia-open-dkms')))
    latest = check('NVIDIA tag', nvidia_tag)
    print(f'已加载 {loaded}；extra {package}；NVIDIA 最新 tag {latest}')
    targets = {v for v in (loaded, package, latest) if v}
    root = WS / 'nvidia/nvrm'
    local = check('本地 nvrm', lambda: versions((root / 'src/compat_data.rs').read_text()))
    ours = check('本地 abi.map', lambda: local_versions(local[1], (root / 'tools/abi.map').read_bytes())) if local else None
    if ours:
        targets.update(ours.keys() - local[1].keys())
        for v in sorted(targets):
            print(f'  {v}：本地源码 {ours.get(v, "无精确记录")}')

    print('== Waydroid 集成与独立驱动')
    stable = check('最新稳定发行', lambda: one(r'^v\d+\.\d+\.\d+$', api(f'{INTEGRATION}/releases/latest')['tag_name']))
    if stable:
        check(stable, pinned_driver, '稳定版', stable, ours, targets)
    live = check('开发版', lambda: sha(api(f'{INTEGRATION}/commits/main')['sha']))
    if live:
        check('开发版 pin', pinned_driver, '开发版', live, ours, targets)
    head = check('独立驱动 HEAD', lambda: sha(api(f'{DRIVER}/commits/HEAD')['sha']))
    if head:
        check('独立驱动 HEAD', driver, 'HEAD', head, ours, targets)
    if not args.no_fetch:
        check('fetch', git, WN, 'fetch', '-q', 'origin', '--tags')
    check('集成提交', integration, live)
    check('ATV system', atv)
    tables = check('补丁基线', lambda: parse_bases(BASES.read_text()))
    if tables:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for label, rows in zip(('普通补丁', '系统安全源码（未部署）'), tables):
                print(f'== {label}')
                jobs = [(r['目录'], pool.submit(baseline, r)) for r in rows if r['目录'] != 'waydroid-nvidia']
                for name, job in jobs:
                    result = check(name, job.result)
                    if result:
                        print(f'{name}：{result}')
    check('Gerrit 509993', gerrit)
    return int(failed)


if __name__ == '__main__':
    raise SystemExit(main())
