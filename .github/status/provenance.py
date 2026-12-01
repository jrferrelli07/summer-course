"""SR-02 committed inputs, versioned Git-object fingerprint and remote verification.
No remote plan bodies are retrieved. Fingerprints are consistency evidence, not signatures.
"""
from __future__ import annotations
import base64
import hashlib
import json
import re
import subprocess
from pathlib import PurePosixPath
from collections import deque
from urllib.parse import quote

VERSION = 1
ALGORITHM = 'sha256-canonical-json-git-sha1-v1'
CONFIG = '.github/status/config.json'
GENERATOR = '.github/status/generate.py'
MODULE = '.github/status/provenance.py'
EXCLUDED = frozenset({'archive','archives','vendor','node_modules','.git','_scratch','fixtures'})
MAX_ANCESTRY_COMMITS = 32
REGULAR = {'100644','100755'}
OID = re.compile(r'[0-9a-f]{40}\Z')
DIGEST = re.compile(r'[0-9a-f]{64}\Z')
REPO = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z')

class EvidenceError(ValueError): pass
class IncompleteEvidence(EvidenceError): pass

def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')

def require_oid(value):
    if not isinstance(value,str) or not OID.fullmatch(value):
        raise EvidenceError('invalid Git SHA-1 object ID')
    return value

def safe_path(value):
    if not isinstance(value,str) or not value or '\\' in value or any(ord(c)<32 or ord(c)==127 for c in value):
        raise EvidenceError('unsafe path')
    p=PurePosixPath(value)
    if p.is_absolute() or str(p)!=value or '..' in p.parts or value=='.':
        raise EvidenceError('unsafe path')
    return value

def validate_config(config, repo, branch):
    if not isinstance(config,dict) or not REPO.fullmatch(repo) or config.get('repository')!=repo or config.get('default_branch')!=branch:
        raise EvidenceError('configuration identity mismatch')
    roots=config.get('plan_roots')
    if not isinstance(roots,list) or any(not isinstance(p,str) for p in roots):
        raise EvidenceError('invalid plan roots')
    roots=[safe_path(p) for p in roots]
    if len(set(roots))!=len(roots): raise EvidenceError('duplicate roots')
    return sorted(roots)

def relevant(path, roots):
    return path.endswith('.plan.md') and any(path.startswith(r+'/') for r in roots) and not any(p.lower() in EXCLUDED for p in PurePosixPath(path).parts)

def descriptor(tree, config, repo, branch):
    roots=validate_config(config,repo,branch)
    required={CONFIG,GENERATOR,MODULE}
    entries=[]
    for path,(mode,oid) in sorted(tree.items()):
        if path not in required and not relevant(path,roots):
            # A submodule at or inside a root can conceal plans; fail closed.
            if mode=='160000' and any(path==r or path.startswith(r+'/') or r.startswith(path+'/') for r in roots):
                raise EvidenceError('submodule intersects plan scope')
            continue
        safe_path(path)
        if mode not in REGULAR: raise EvidenceError('nonregular relevant object')
        entries.append([path,mode,require_oid(oid)])
        required.discard(path)
    if required: raise EvidenceError('missing committed generator/config input')
    return {'algorithm':ALGORITHM,'fingerprint_version':VERSION,'manifest_schema_version':1,'repository':repo,'default_branch':branch,'plan_roots':roots,'entries':entries}

def fingerprint(desc): return hashlib.sha256(canonical(desc)).hexdigest()

def git(root,*args):
    return subprocess.check_output(['git','-C',str(root),*args],stderr=subprocess.PIPE)

def resolve(root, revision='HEAD'):
    return require_oid(git(root,'rev-parse','--verify','--end-of-options',revision+'^{commit}').decode().strip())

def local_tree(root,sha):
    result={}
    for record in git(root,'ls-tree','-r','-z',require_oid(sha)).split(b'\0'):
        if not record: continue
        meta,path=record.split(b'\t',1)
        mode,kind,oid=meta.decode('ascii').split()
        path=path.decode('utf-8')
        if path in result: raise EvidenceError('duplicate tree path')
        result[path]=(mode,require_oid(oid))
    return result

def blob_oid(raw):
    return hashlib.sha1(b'blob '+str(len(raw)).encode()+b'\0'+raw).hexdigest()

def local_blob(root,oid):
    oid=require_oid(oid)
    size=int(git(root,'cat-file','-s',oid))
    if size>8_000_000: raise EvidenceError('oversized input')
    raw=git(root,'cat-file','blob',oid)
    if blob_oid(raw)!=oid: raise EvidenceError('blob mismatch')
    return raw

def local_inputs(root,revision='HEAD'):
    sha=resolve(root,revision); tree=local_tree(root,sha)
    if CONFIG not in tree or tree[CONFIG][0] not in REGULAR: raise EvidenceError('missing regular config')
    config=json.loads(local_blob(root,tree[CONFIG][1]))
    desc=descriptor(tree,config,config['repository'],config['default_branch'])
    return sha,config,desc

def generate_committed(root,parse_plan,summarize,revision='HEAD'):
    sha,config,desc=local_inputs(root,revision)
    plans=[parse_plan(path,local_blob(root,oid)) for path,mode,oid in desc['entries'] if relevant(path,desc['plan_roots'])]
    fp=fingerprint(desc)
    result={'schema_version':1,'repository':desc['repository'],'default_branch':desc['default_branch'],'coverage':'configured_roots' if desc['plan_roots'] else 'no_configured_plan_roots','plan_roots':desc['plan_roots'],'input_sha256':fp,'source_revision':sha,'provenance':{'generator_version':'sr02-v1','source_revision':sha,'input_sha256':fp,'input_fingerprint_version':VERSION,'fingerprint_algorithm':ALGORITHM,'input_scope':desc['plan_roots'],'publication_authority':'repository_governance'},'summary':summarize(plans),'plans':plans}
    # Only preserve provenance from a committed manifest whose full content matches the regeneration.
    tree=local_tree(root,sha)
    prior_entry=tree.get('STATUS_MANIFEST.json')
    if prior_entry and prior_entry[0] in REGULAR:
        try:
            prior=json.loads(local_blob(root,prior_entry[1])); p=validate_provenance(prior)
            if p and p['input_sha256']==fp:
                oldsha=p['source_revision']
                # Source must resolve and be ancestral; check actual original inputs too.
                if subprocess.run(['git','-C',str(root),'merge-base','--is-ancestor',oldsha,sha],capture_output=True).returncode==0:
                    _,_,old_desc=local_inputs(root,oldsha)
                    if fingerprint(old_desc)==fp:
                        result['provenance']['source_revision']=oldsha
                        result['source_revision']=oldsha
                        if result!=prior:
                            result['provenance']['source_revision']=sha
                            result['source_revision']=sha
        except (EvidenceError,KeyError,TypeError,ValueError,OSError,subprocess.SubprocessError): pass
    return result

def validate_provenance(data):
    if not isinstance(data,dict): raise EvidenceError('manifest not an object')
    if 'provenance' not in data: return None
    p=data['provenance']
    if not isinstance(p,dict): raise EvidenceError('invalid provenance')
    require_oid(p.get('source_revision'))
    if data.get('source_revision',p['source_revision'])!=p['source_revision']: raise EvidenceError('contradictory source revision')
    digest=p.get('input_sha256')
    if not isinstance(digest,str) or not DIGEST.fullmatch(digest) or data.get('input_sha256')!=digest:
        raise EvidenceError('invalid or contradictory digest')
    if p.get('input_fingerprint_version')!=VERSION or p.get('fingerprint_algorithm')!=ALGORITHM or p.get('generator_version')!='sr02-v1':
        raise EvidenceError('unsupported provenance version')
    if p.get('publication_authority')!='repository_governance' or p.get('input_scope')!=data.get('plan_roots'):
        raise EvidenceError('invalid authority/scope')
    return p

STATES = ('completed','in_progress','pending','cancelled')
KINDS = {'tracked','legacy','unclassified','invalid','pointer','historical'}

def validate_inventory(data, expected_paths):
    """Verify internal metadata and scope; does not re-parse remote plan bodies."""
    plans=data.get('plans'); summary=data.get('summary')
    if not isinstance(plans,list) or not isinstance(summary,dict): raise EvidenceError('missing inventory')
    seen=set(); tracked=[]; unknown=excluded=0
    for plan in plans:
        if not isinstance(plan,dict): raise EvidenceError('invalid plan record')
        path=safe_path(plan.get('path')); kind=plan.get('kind')
        if path in seen or kind not in KINDS: raise EvidenceError('duplicate or invalid plan record')
        seen.add(path)
        if kind=='tracked':
            counts=plan.get('counts'); todos=plan.get('open_todos')
            if not isinstance(counts,dict) or any(type(counts.get(k)) is not int or counts[k]<0 for k in STATES) or not isinstance(todos,list):
                raise EvidenceError('invalid tracked counts')
            ids=set(); active=dict.fromkeys(('pending','in_progress'),0)
            for todo in todos:
                if not isinstance(todo,dict) or not isinstance(todo.get('id'),str) or not todo['id'].strip() or todo['id'] in ids or todo.get('status') not in active:
                    raise EvidenceError('invalid active todo')
                ids.add(todo['id']); active[todo['status']]+=1
            if any(active[k]!=counts[k] for k in active): raise EvidenceError('active todo/count mismatch')
            tracked.append(counts)
        elif kind in ('pointer','historical'): excluded+=1
        else: unknown+=1
    if seen!=set(expected_paths): raise EvidenceError('manifest paths differ from source scope')
    expected={'plan_documents':len(plans),'tracked_plans':len(tracked),'open_plans':sum(c['pending']+c['in_progress']>0 for c in tracked),'unclassified_plans':unknown,'pointer_or_historical':excluded}
    if any(type(summary.get(k)) is not int or summary[k]!=v for k,v in expected.items()): raise EvidenceError('summary mismatch')
    totals=summary.get('todo_counts')
    if not isinstance(totals,dict) or any(type(totals.get(k)) is not int or totals[k]!=sum(c[k] for c in tracked) for k in STATES): raise EvidenceError('todo summary mismatch')


class RemoteVerifier:
    """GET callback accepts relative API path and returns parsed JSON or raises.
    Cache immutable objects within a single aggregation. Never trusts truncated trees.
    """
    def __init__(self,get): self.get=get; self.cache={}
    def request(self,path):
        if path not in self.cache: self.cache[path]=self.get(path)
        value=self.cache[path]
        if not isinstance(value,dict): raise IncompleteEvidence('missing API response')
        return value
    def head(self,repo,branch):
        if not REPO.fullmatch(repo): raise EvidenceError('invalid repo')
        return require_oid(self.request(f'/repos/{repo}/commits/{quote(branch,safe="")}').get('sha'))
    def commit_metadata(self,repo,sha):
        sha=require_oid(sha)
        body=self.request(f'/repos/{repo}/git/commits/{sha}')
        if body.get('sha')!=sha or not isinstance(body.get('parents'),list): raise IncompleteEvidence('commit identity mismatch or missing parents')
        require_oid(body['tree']['sha'])
        for parent in body['parents']: require_oid(parent['sha'])
        return body
    def commit(self,repo,sha):
        return self.commit_metadata(repo,sha)['tree']['sha']
    def ancestry(self,repo,source,head):
        # No compare endpoint: even paginated comparisons may contain plan patches.
        queue=deque([head]); seen=set()
        while queue and len(seen)<MAX_ANCESTRY_COMMITS:
            sha=queue.popleft()
            if sha==source: return True
            if sha in seen: continue
            seen.add(sha)
            for parent in self.commit_metadata(repo,sha)['parents']:
                if parent['sha']==source: return True
                if parent['sha'] not in seen: queue.append(parent['sha'])
        return False
    def tree(self,repo,sha):
        tree_id=self.commit(repo,sha)
        body=self.request(f'/repos/{repo}/git/trees/{tree_id}?recursive=1')
        if body.get('sha')!=tree_id or body.get('truncated') is not False or not isinstance(body.get('tree'),list):
            raise IncompleteEvidence('incomplete tree')
        result={}
        for entry in body['tree']:
            path=safe_path(entry['path'])
            if entry.get('type')=='tree': continue
            if path in result: raise IncompleteEvidence('duplicate path')
            mode=entry.get('mode'); kind=entry.get('type')
            if (mode=='160000' and kind!='commit') or (mode!='160000' and kind!='blob'):
                raise IncompleteEvidence('unsupported tree entry')
            result[path]=(mode,require_oid(entry.get('sha')))
        return result
    def blob(self,repo,oid):
        oid=require_oid(oid); body=self.request(f'/repos/{repo}/git/blobs/{oid}')
        if body.get('sha')!=oid or body.get('encoding')!='base64' or type(body.get('size')) is not int or not 0<=body['size']<=8_000_000:
            raise IncompleteEvidence('invalid blob response')
        raw=base64.b64decode(''.join(body['content'].split()),validate=True)
        if len(raw)!=body['size'] or blob_oid(raw)!=oid: raise IncompleteEvidence('blob mismatch')
        return raw
    def inputs(self,repo,branch,sha):
        tree=self.tree(repo,sha)
        if CONFIG not in tree or tree[CONFIG][0] not in REGULAR: raise IncompleteEvidence('configuration unavailable')
        config=json.loads(self.blob(repo,tree[CONFIG][1]))
        return descriptor(tree,config,repo,branch)
    def verify(self,repo,branch,head,data):
        """A state in the published index is a snapshot, not perpetual live truth."""
        def state(value,reason,source=None):
            return {'state':value,'reason_code':reason,'source_revision':source,'publication_revision':None,'verification_method':'pinned_git_tree_comparison' if value in ('current','stale') else None}
        if data is None: return state('unavailable','manifest_unavailable')
        try:
            if data.get('repository')!=repo or data.get('default_branch')!=branch or data.get('schema_version')!=1:
                raise EvidenceError('manifest identity mismatch')
            p=validate_provenance(data)
        except (EvidenceError,TypeError,AttributeError): return state('invalid','invalid_manifest_provenance')
        coverage=data.get('coverage')
        if coverage=='bootstrap_inventory': return state('unknown','bootstrap_inventory')
        if coverage=='no_configured_plan_roots':
            if data.get('plan_roots') or data.get('plans'): return state('invalid','contradictory_empty_scope')
            return state('not_applicable','no_configured_roots')
        if p is None: return state('unknown','legacy_no_provenance')
        if coverage!='configured_roots': return state('unknown','unsupported_coverage')
        source=p['source_revision']
        try:
            require_oid(head)
            if not self.ancestry(repo,source,head):
                return state('unknown','ancestry_not_established_within_bound',source)
            old=self.inputs(repo,branch,source)
            if old['plan_roots']!=p['input_scope'] or fingerprint(old)!=p['input_sha256']:
                return state('invalid','source_fingerprint_mismatch',source)
            try:
                validate_inventory(data,[path for path,mode,oid in old['entries'] if relevant(path,old['plan_roots'])])
            except (EvidenceError,TypeError,KeyError):
                return state('invalid','manifest_inventory_mismatch',source)
            head_tree=self.tree(repo,head)
            old_entries={path:(mode,oid) for path,mode,oid in old['entries']}
            # Known rule/config deletion or change is stale even if new config is unreadable.
            if any(head_tree.get(path)!=old_entries[path] for path in (CONFIG,GENERATOR,MODULE)):
                return state('stale','generation_rules_changed',source)
            new_relevant={path:(mode,oid) for path,(mode,oid) in head_tree.items() if path in (CONFIG,GENERATOR,MODULE) or relevant(path,old['plan_roots'])}
            if new_relevant!=old_entries: return state('stale','relevant_inputs_changed',source)
            new=self.inputs(repo,branch,head)
            if fingerprint(new)!=p['input_sha256']: return state('stale','relevant_inputs_changed',source)
            return state('current','relevant_inputs_unchanged',source)
        except (EvidenceError,KeyError,TypeError,ValueError,OSError,RuntimeError):
            return state('unknown','verification_evidence_incomplete',source)

    def content(self,repo,sha,path):
        safe_path(path); require_oid(sha)
        body=self.request(f'/repos/{repo}/contents/{quote(path,safe="/")}?ref={sha}')
        if body.get('type')!='file' or body.get('path')!=path or body.get('encoding')!='base64' or type(body.get('size')) is not int or not 0<=body['size']<=1_000_000:
            raise EvidenceError('invalid contents payload')
        raw=base64.b64decode(''.join(body['content'].split()),validate=True)
        if len(raw)!=body['size'] or blob_oid(raw)!=require_oid(body.get('sha')): raise EvidenceError('contents identity mismatch')
        return raw


def check_executed_code(root, revision):
    """CLI safety: the working copy of the executable code must equal committed inputs."""
    tree=local_tree(root,resolve(root,revision))
    for path in (GENERATOR,MODULE):
        entry=tree.get(path)
        if not entry or entry[0] not in REGULAR or (root/path).is_symlink():
            raise EvidenceError('executed generator is not a regular committed file: '+path)
        raw=(root/path).read_bytes()
        if blob_oid(raw)!=entry[1] and blob_oid(raw.replace(b'\r\n',b'\n'))!=entry[1]:
            raise EvidenceError('executed generator differs from committed source: '+path)


def annotate_portfolio(portfolio, assessments):
    """Stable per-repository join; no duplicated provenance or verification clocks."""
    portfolio.pop('generated_at',None)
    totals={k:0 for k in ('current','stale','unknown','unavailable','invalid','not_applicable')}
    tasks=dict.fromkeys(totals,0)
    for row in portfolio['repositories']:
        f=assessments.get(row['repository'],{'state':'unknown','reason_code':'not_verified','source_revision':None,'publication_revision':None,'verification_method':None})
        row['freshness']=f
        if f.get('source_revision'): row['source_revision']=f['source_revision']
        row['source_state']='unavailable' if f['state']=='unavailable' else ('invalid' if f['state']=='invalid' else 'available' if row.get('state')!='bootstrap_inventory' or f['reason_code']=='bootstrap_inventory' else 'unknown')
        row['coverage']=row.get('state') if row['source_state']=='available' or (row['source_state']=='invalid' and row.get('state')!='bootstrap_inventory') else None
    by_repo={r['repository']:r['freshness']['state'] for r in portfolio['repositories']}
    for plan in portfolio['open_plans']:
        state=by_repo[plan['repository']]; totals[state]+=1
        counts=plan.get('counts') or {}; tasks[state]+=counts.get('pending',0)+counts.get('in_progress',0)
    summary=portfolio['portfolio_summary']; summary['known_open_plans_by_freshness']=totals; summary['known_remaining_tasks_by_freshness']=tasks
    summary['repositories_by_freshness']={k:sum(v==k for v in by_repo.values()) for k in totals}
    summary['freshness_assessment']='published_snapshot_not_live_guarantee'
    return portfolio


def render_freshness(portfolio):
    """Append a concise freshness view without repeating individual plan metadata."""
    lines=['','## Freshness (last published assessment, not a live guarantee)','', 'Declared committed plan metadata; freshness is not execution readiness, acceptance or permission to execute. Join each open plan to its repository row. Unknown, stale and unavailable sources are provisional.','', '| Repository | Source availability | Coverage | Freshness | Source revision | Reason |','|---|---|---|---|---|---|']
    for row in portfolio['repositories']:
        f=row['freshness']; values=[row['repository'],row['source_state'],row['coverage'],f['state'],(f.get('source_revision') or '')[:12],f['reason_code']]
        dash = '\u2014'
        lines.append(
            '| '
            + ' | '.join(
                str(v if v is not None and v != '' else dash)
                .replace('&', '&amp;')
                .replace('|', '&#124;')
                .replace('<', '&lt;')
                .replace('>', '&gt;')
                .replace('\n', ' ')
                .replace('\r', ' ')
                for v in values
            )
            + ' |'
        )
    s=portfolio['portfolio_summary']; lines+=['','Known open plans by freshness: '+', '.join(f'{k}: {v}' for k,v in s['known_open_plans_by_freshness'].items())+'.','']
    return '\n'.join(lines)


def assert_private_hub(origin, metadata, hub='jrferrelli07/programming'):
    """Fail closed before writing portfolio metadata, even on a copied script."""
    allowed=('https://github.com/'+hub,'git@github.com:'+hub,'ssh://git@github.com/'+hub)
    if not isinstance(origin,str) or origin.strip().removesuffix('.git') not in allowed:
        raise EvidenceError('portfolio aggregation is restricted to the private programming hub')
    if not isinstance(metadata,dict) or metadata.get('full_name')!=hub or metadata.get('private') is not True:
        raise EvidenceError('cannot verify private hub visibility; refusing portfolio write')
