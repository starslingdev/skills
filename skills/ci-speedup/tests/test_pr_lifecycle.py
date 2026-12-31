"""Generic lifecycle fixtures; no repository captures."""
import importlib
import sys
from pathlib import Path
from datetime import datetime, timedelta, timezone
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))


def module():
    return importlib.import_module('pr_lifecycle')


def ts(seconds):
    return (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)).isoformat()


def check(start, end, conclusion='SUCCESS', name='test'):
    return dict(name=name, startedAt=ts(start), completedAt=ts(end), conclusion=conclusion)


def connection(nodes, more=False):
    return dict(nodes=nodes, pageInfo=dict(hasNextPage=more, endCursor='next' if more else None))


def commit(push, checks, oid):
    return dict(commit=dict(oid=oid, committedDate=ts(push), checkSuites=connection([dict(checkRuns=connection(checks))])))


def head(oid, contexts):
    return connection([dict(commit=dict(oid=oid, statusCheckRollup=dict(contexts=connection(contexts))))])


def pr(checks=None, extra_contexts=()):
    final = checks or [check(500, 600)]
    return dict(createdAt=ts(0), mergedAt=ts(1000), headRefOid='b',
                commits=connection([commit(0, [check(100, 200, 'FAILURE')], 'a'),
                                    commit(400, final, 'b')]),
                head=head('b', [dict(c, __typename='CheckRun') for c in final] + list(extra_contexts)),
                timelineItems=connection([]))


def test_exact_partition():
    row = module().measure_pr(pr(), ['test'])
    assert row == dict(ci_running=.2, red_waiting=.2, green_waiting=.4, everything_else=.2, final_commit_ci=.1)


def test_overlaps_are_unioned_and_red_wait_excludes_running():
    p = pr([check(500, 650), check(600, 700, name='lint')])
    assert module().measure_pr(p, ['test', 'lint'])['ci_running'] == .3


@pytest.mark.parametrize('final,green,expected', [(.099,.251,True),(.1,.5,False),(.05,.25,False)])
def test_headline_strict_thresholds(final, green, expected):
    data = dict(status='measured', sample_size=1, shares={k:dict(median=v,p90=v) for k,v in dict(ci_running=.2,red_waiting=.1,green_waiting=green,everything_else=.2,final_commit_ci=final).items()})
    assert ('CI is not where your PRs wait.' in module().render(data)) == expected


def test_query_failure_discards_all_partial_results():
    calls=[]
    def query(q):
        calls.append(q)
        return dict(data=dict(repository=dict(pullRequests=connection([pr()], True)))) if len(calls)==1 else None
    result = module().collect(query, 'sample/project', ['test'])
    assert result['status'] == 'not measured'
    assert 'shares' not in result
    assert 'query 2 failed' in module().render(result)


def test_budget_is_four_queries_with_ten_prs_each():
    calls=[]
    def query(q):
        calls.append(q)
        page = connection([pr() for _ in range(10)], True)
        page['pageInfo']['endCursor'] = str(len(calls))
        return dict(data=dict(repository=dict(pullRequests=page)))
    result=module().collect(query,'sample/project',['test'])
    assert len(calls)==4
    assert all('pullRequests(first: 10,' in q for q in calls)
    assert result['sample_size']==40


def _firsts(query):
    import re
    return [int(n) for n in re.findall(r'\bfirst: (\d+)', query)]


def test_query_reads_actions_jobs_within_graphql_limits():
    # Installed apps open empty check suites on every commit, so an unfiltered
    # five-suite window truncated nearly every PR, and 25 PRs of full job history
    # exceeded GitHub's per-query resource limits. Read only GitHub Actions suites
    # (app 15368) and ten PRs per query; the worst-case node count stays bounded.
    query=module()._query('sample/project',None)
    assert 'pullRequests(first: 10,' in query
    assert 'checkSuites(first: 10, filterBy: {appId: 15368})' in query
    prs, timeline, rollup, commits, suites, runs = _firsts(query)
    assert prs*(timeline+rollup+commits*suites*runs) <= 200_000


def test_skipped_job_reported_as_ending_before_it_started_counts_as_zero():
    # GitHub stamps skipped jobs (`if:` false) with a completion a few seconds
    # before their start. That is a zero-length job, not an unreadable PR.
    skipped=check(560,550,'SKIPPED',name='optional')
    assert module().measure_pr(pr([check(500,600),skipped]),['test'])==module().measure_pr(pr(),['test'])


def test_job_cancelled_before_it_started_counts_as_zero():
    # A job a newer push cancels before it starts (a concurrency group) gets the
    # same completed-before-started stamp as a skipped job.
    cancelled=check(560,550,'CANCELLED',name='superseded')
    assert module().measure_pr(pr([check(500,600),cancelled]),['test'])==module().measure_pr(pr(),['test'])


def test_failed_job_that_ends_before_it_starts_is_still_unreadable():
    with pytest.raises(ValueError,match='incomplete check interval'):
        module().measure_pr(pr([check(500,600),check(560,550,'FAILURE',name='optional')]),['test'])


def test_headline_reads_the_median_not_the_tail():
    shares={k:dict(median=.05,p90=.05) for k in ('ci_running','red_waiting','everything_else','final_commit_ci')}
    shares['green_waiting']=dict(median=.2,p90=.9)
    data=dict(status='measured',sample_size=10,sampled=10,excluded={},shares=shares)
    assert 'CI is not where your PRs wait.' not in module().render(data)


def test_red_wait_ends_at_the_next_commit_not_a_later_one():
    p=pr()
    p['commits']['nodes'].insert(1,commit(300,[],'mid'))
    assert module().measure_pr(p,['test'])['red_waiting']==.1


def test_commit_dated_after_merge_never_ends_a_red_wait():
    p=pr([check(500,600),check(600,700,'FAILURE',name='lint')])
    p['commits']['nodes'].insert(0,commit(1200,[],'skewed'))
    assert module().measure_pr(p,['test'])['red_waiting']==.2


def test_running_and_red_outrank_later_categories():
    # A slow job still running after the failure keeps that time in CI running,
    # and a red interval that overlaps green time is not counted twice.
    p=pr([check(500,600),check(600,700,'FAILURE',name='lint')])
    p['commits']['nodes'][0]['commit']['checkSuites']['nodes'][0]['checkRuns']['nodes'].append(check(150,300,name='build'))
    p['commits']['nodes'].insert(0,commit(800,[],'out-of-order'))
    row=module().measure_pr(p,['test'])
    assert row==dict(ci_running=.4,red_waiting=.2,green_waiting=.2,everything_else=.2,final_commit_ci=.2)


def test_graphql_errors_alongside_data_are_not_measured():
    page=connection([pr() for _ in range(10)])
    result=module().collect(lambda q:dict(data=dict(repository=dict(pullRequests=page)),errors=[{'type':'X'}]),
                            'sample/project',['test'])
    assert result=={'status':'not measured','reason':'query 1 failed','queries':1}


def test_median_and_nearest_rank_p90(monkeypatch):
    m=module()
    values=iter([i/100 for i in (7,1,10,3,5,2,9,4,8,6)])
    monkeypatch.setattr(m,'measure_pr',lambda p,r:{k:next(values) if k=='ci_running' else 0 for k in
                        ('ci_running','red_waiting','green_waiting','everything_else','final_commit_ci')})
    result=m.collect(paged([pr() for _ in range(10)]),'sample/project',['test'])
    assert result['shares']['ci_running']==dict(median=.055,p90=.09)


def test_final_commit_share_reads_the_merged_head():
    assert module().measure_pr(pr([check(500,550)]),['test'])['final_commit_ci']==.05


def test_checks_outside_the_pr_lifetime_are_not_counted():
    p=pr()
    p['commits']['nodes'][0]['commit']['checkSuites']['nodes'][0]['checkRuns']['nodes'].append(check(-300,-100,'FAILURE',name='early'))
    row=module().measure_pr(p,['test'])
    assert row['ci_running']==.2 and row['red_waiting']==.2


def test_required_check_finishing_after_merge_is_left_out():
    with pytest.raises(ValueError,match='after merge'):
        module().measure_pr(pr([check(500,1100)]),['test'])


def test_latest_attempt_of_a_required_check_decides_green():
    retried=dict(check(500,550,'FAILURE'),__typename='CheckRun')
    assert module().measure_pr(pr(extra_contexts=[retried]),['test'])['green_waiting']==.4


def test_oversized_page_is_malformed():
    result=module().collect(paged([pr() for _ in range(11)]),'sample/project',['test'])
    assert result['status']=='not measured' and result['reason']=='malformed PR page'


def test_required_check_from_another_app_sets_green_start():
    # A required commit status (or another app's check) lives only in the final
    # commit's rollup, never in the Actions suites.
    status=dict(__typename='StatusContext', context='preview', state='SUCCESS', createdAt=ts(700))
    row=module().measure_pr(pr(extra_contexts=[status]),['test','preview'])
    assert row==dict(ci_running=.2,red_waiting=.2,green_waiting=.3,everything_else=.3,final_commit_ci=.1)


def test_required_status_not_green_is_left_out():
    status=dict(__typename='StatusContext', context='preview', state='PENDING', createdAt=ts(700))
    with pytest.raises(ValueError,match='not green'):
        module().measure_pr(pr(extra_contexts=[status]),['test','preview'])


def test_final_commit_rollup_must_be_the_merged_head():
    p=pr();p['head']=head('stale',p['head']['nodes'][0]['commit']['statusCheckRollup']['contexts']['nodes'])
    with pytest.raises(ValueError,match='final commit'):
        module().measure_pr(p,['test'])


@pytest.mark.parametrize('field', ['commits','timelineItems','checkSuites','checkRuns'])
def test_truncated_nested_connections_never_claim_complete(field):
    p=pr()
    node=p
    if field in ('checkSuites','checkRuns'):
        node=p['commits']['nodes'][0]['commit']
    if field=='checkRuns':
        node=node['checkSuites']['nodes'][0]
    node[field]['pageInfo']['hasNextPage']=True
    with pytest.raises(ValueError, match='truncated'):
        module().measure_pr(p,['test'])


@pytest.mark.parametrize('required', [['unobserved'],['test','unobserved']])
def test_unknown_required_checks_do_not_invent_green_wait(required):
    with pytest.raises(ValueError,match='required checks'):
        module().measure_pr(pr(),required)


def test_missing_commit_timestamp_is_not_invented():
    p=pr();p['commits']['nodes'][1]['commit']['committedDate']=None
    with pytest.raises(ValueError,match='commit timestamp'):
        module().measure_pr(p,['test'])


def test_report_block_is_integrated_even_without_a_pole():
    m=module()
    import blocking_path
    report=blocking_path.render({'findings':[], 'pr_lifecycle':dict(status='not measured',reason='query 1 failed')})
    assert "Where your PRs' time goes" in report
    assert 'not measured: query 1 failed' in report


def test_timezone_free_dates_are_not_measured():
    p=pr();p['createdAt']='2026-01-01T00:00:00'
    with pytest.raises(ValueError,match='timezone'):
        module().measure_pr(p,['test'])


def test_graphql_requests_supported_commit_timestamp():
    query=module()._query('sample/project',None)
    assert 'committedDate' in query and 'pushedDate' not in query
    assert 'HEAD_REF_FORCE_PUSHED_EVENT' in query


def test_sample_follows_recent_merges_not_recent_creation():
    # Newest-created merged PRs drop every long-lived PR that was opened earlier but
    # merged recently, so the sample skews short. Update time tracks merge time.
    query=module()._query('sample/project',None)
    assert 'field: UPDATED_AT' in query and 'CREATED_AT' not in query
    data=dict(status='measured',sample_size=1,sampled=1,excluded={},
              shares={k:dict(median=.1,p90=.1) for k in ('ci_running','red_waiting','green_waiting','everything_else','final_commit_ci')})
    text=module().render(data)
    assert 'most recently updated' in text and 'creation time' not in text


def test_rewritten_history_discards_all_lifecycle_shares():
    rewritten=pr()
    rewritten['timelineItems']=connection([{'__typename':'HeadRefForcePushedEvent'}])
    page=connection([pr(),rewritten])
    result=module().collect(lambda q:dict(data=dict(repository=dict(pullRequests=page))),
                            'sample/project',['test'])
    assert result['status']=='not measured'
    assert 'shares' not in result
    assert 'rewritten commit history' in module().render(result)


def paged(*pages):
    calls=[]
    def query(q):
        calls.append(q)
        page=connection(pages[len(calls)-1], len(calls)<len(pages))
        if page['pageInfo']['hasNextPage']:
            page['pageInfo']['endCursor']=str(len(calls))
        return dict(data=dict(repository=dict(pullRequests=page)))
    return query


def rewritten_pr():
    p=pr()
    p['timelineItems']=connection([{'__typename':'HeadRefForcePushedEvent'}])
    return p


def test_one_unmeasurable_pr_is_excluded_and_disclosed_not_fatal():
    # A single force-pushed PR must not blank the whole block: the rest are measured
    # and the report names how many were left out and why.
    result=module().collect(paged([pr() for _ in range(10)],[pr(),rewritten_pr()]),
                            'sample/project',['test'])
    assert result['status']=='measured'
    assert result['sample_size']==11 and result['sampled']==12
    assert result['shares']['ci_running']['median']==.2
    text=module().render(result)
    assert 'Measured 11 of 12' in text and '1 rewritten commit history' in text


def test_too_few_measurable_prs_is_not_measured():
    page=connection([pr() for _ in range(9)]+[rewritten_pr()])
    result=module().collect(lambda q:dict(data=dict(repository=dict(pullRequests=page))),
                            'sample/project',['test'])
    assert result['status']=='not measured' and 'shares' not in result
    assert 'only 9 of 10' in module().render(result)


def test_malformed_pr_node_still_refuses_the_whole_block():
    result=module().collect(paged([pr() for _ in range(10)],[pr(),None]),'sample/project',['test'])
    assert result['status']=='not measured' and 'shares' not in result


def _verify():
    import importlib.util
    spec=importlib.util.spec_from_file_location('lifecycle_vr',Path(__file__).with_name('verify_report.py'))
    vr=importlib.util.module_from_spec(spec);sys.modules[spec.name]=vr;spec.loader.exec_module(vr)
    return vr


def _measured(final,green,ci=.3):
    shares={k:dict(median=.05,p90=.1) for k in ('red_waiting','everything_else')}
    shares.update(ci_running=dict(median=ci,p90=ci),green_waiting=dict(median=green,p90=green),
                  final_commit_ci=dict(median=final,p90=final))
    return module().render(dict(status='measured',sample_size=12,sampled=14,excluded={'x':2},shares=shares))


@pytest.mark.parametrize('final,green',[(.05,.5),(.2,.5),(.05,.1),(.0999,.2501)])
def test_verify_report_accepts_every_rendered_lifecycle_block(final,green):
    import blocking_path
    report=blocking_path.render({'findings':[],'pr_lifecycle':None})
    for block in (_measured(final,green), module().render(dict(status='not measured',reason='query 1 failed'))):
        check=_verify().check_pr_lifecycle_block('# t\n\n'+block+'\n| Repository | x |\n')
        assert check.ok and not check.skipped, check.detail
    assert _verify().check_pr_lifecycle_block(report).ok


def test_verify_report_rejects_a_headline_its_shares_do_not_support():
    vr=_verify()
    tampered=_measured(.2,.5).replace("**Where your PRs' time goes**\n","**Where your PRs' time goes**\n\n"+module().HEADLINE+'\n')
    assert not vr.check_pr_lifecycle_block(tampered).ok
    withheld=_measured(.05,.5).replace(module().HEADLINE,'')
    assert not vr.check_pr_lifecycle_block(withheld).ok
    inverted=_measured(.05,.5).replace('| CI running | 30.0% | 30.0% |','| CI running | 3.0% | 3.0% |')
    assert not vr.check_pr_lifecycle_block(inverted).ok
    assert not vr.check_pr_lifecycle_block("**Where your PRs' time goes**\n\nnot measured: \n").ok
    assert 'check_pr_lifecycle_block(report, findings_path),' in Path(vr.__file__).read_text()


def test_graphql_transport_records_and_replays_without_extra_requests(tmp_path,monkeypatch):
    import collect_runs as cr
    import json
    calls=[]
    class Response:
        returncode=0
        stdout=json.dumps({'data':{'repository':None}})
    monkeypatch.setattr(cr.subprocess,'run',lambda *a,**kw:(calls.append(a) or Response()))
    client=cr.GhClient()
    client._record_dir=tmp_path
    client._fixtures_dir=None
    assert client.graphql('query { viewer { login } }') == {'data':{'repository':None}}
    assert len(calls)==1
    client._fixtures_dir=tmp_path
    assert client.graphql('query { viewer { login } }') == {'data':{'repository':None}}
    assert len(calls)==1


def test_collect_dispatches_lifecycle_and_report_discloses_it(monkeypatch):
    m=module()
    import collect_runs as cr
    import importlib.util
    path=Path(__file__).with_name('test_disclosure_reaches_the_artifact.py')
    spec=importlib.util.spec_from_file_location('lifecycle_integration_fakes',path)
    fake=importlib.util.module_from_spec(spec);sys.modules[spec.name]=fake;spec.loader.exec_module(fake)
    monkeypatch.setattr(cr,'GhClient',fake._TwoWorkflowClient)
    calls=[]
    def collect(*args, **kwargs):
        calls.append((args, kwargs))
        return dict(status='not measured',reason='query 1 failed')
    monkeypatch.setattr(m,'collect',collect)
    doc=cr.collect(fake._doc(),'o/r',max_runs=8,shallow_runs=8)
    assert len(calls)==1 and 'known' in calls[0][1] and doc['pr_lifecycle']['reason']=='query 1 failed'
    import blocking_path
    assert 'not measured: query 1 failed' in blocking_path.render(doc)


def test_draft_wait_is_remainder_not_green_wait():
    p=pr();p['timelineItems']=connection([{'__typename':'ReadyForReviewEvent','createdAt':ts(800)}])
    row=module().measure_pr(p,['test'])
    assert row['green_waiting']==.2
    assert row['red_waiting']==0
    assert row['everything_else']==.6


# --- Decision 3: required checks not readable -> estimate from every final-commit check ---

H = 3600
ESTIMATE = "Estimated: required checks are not readable, so every check on each PR's final commit is treated as required."


def rounds(commits, merge, timeline=(), extra_contexts=()):
    """`commits` is [(oid, committed_at, check_runs)], oldest first; the last is the merged
    head, whose runs (plus `extra_contexts`) also form its status rollup."""
    oid = commits[-1][0]
    rollup = [dict(c, __typename='CheckRun') for c in commits[-1][2]] + list(extra_contexts)
    return dict(createdAt=ts(0), mergedAt=ts(merge), headRefOid=oid,
                commits=connection([commit(at, runs, sha) for sha, at, runs in commits]),
                head=head(oid, rollup), timelineItems=connection(list(timeline)))


def seconds(row, key, p):
    span = datetime.fromisoformat(p['mergedAt']).timestamp() - datetime.fromisoformat(p['createdAt']).timestamp()
    return round(row[key] * span)


def test_unreadable_required_checks_are_measured_as_an_estimate():
    result = module().collect(paged([pr() for _ in range(10)]), 'sample/project', None)
    assert result['status'] == 'measured'
    assert result['basis'] == 'all-final-commit-checks'
    text = module().render(result)
    assert ESTIMATE in text
    assert 'green waiting may be understated' in text


def test_readable_required_checks_keep_the_required_basis_without_a_label():
    result = module().collect(paged([pr() for _ in range(10)]), 'sample/project', ['test'])
    assert result['status'] == 'measured' and result['basis'] == 'required'
    assert result['shares']['green_waiting']['median'] == .4
    assert 'Estimated:' not in module().render(result)


def test_estimate_treats_every_completed_final_check_as_required():
    # An optional check passing later moves the green moment; skipped, neutral and
    # never-completed checks and pending statuses do not count.
    extra = [dict(check(600, 700, name='optional'), __typename='CheckRun'),
             dict(check(650, 900, 'SKIPPED', name='skipped'), __typename='CheckRun'),
             dict(check(650, 900, 'NEUTRAL', name='neutral'), __typename='CheckRun'),
             dict(name='queued', startedAt=None, completedAt=None, conclusion=None, __typename='CheckRun'),
             dict(__typename='StatusContext', context='pending', state='PENDING', createdAt=ts(950))]
    row = module().measure_pr(pr(extra_contexts=extra), None)
    assert row['green_waiting'] == .3


def test_estimate_ignores_checks_that_completed_after_the_merge():
    # A check still running at merge time did not gate it (a coverage upload, a docs
    # build): for the estimate it never completed. Readable required checks keep the
    # stricter rule: a required check finishing after merge leaves the PR out.
    late = [dict(check(600, 1100, name='coverage'), __typename='CheckRun'),
            dict(__typename='StatusContext', context='docs', state='FAILURE', createdAt=ts(1200))]
    assert module().measure_pr(pr(extra_contexts=late), None) == module().measure_pr(pr(), ['test'])
    with pytest.raises(ValueError, match='after merge'):
        module().measure_pr(pr(extra_contexts=late[:1]), ['test', 'coverage'])


def test_estimate_counts_a_check_completing_at_the_merge_second():
    at_merge = [dict(check(600, 1000, 'FAILURE', name='gate'), __typename='CheckRun')]
    with pytest.raises(ValueError, match='not green on final commit'):
        module().measure_pr(pr(extra_contexts=at_merge), None)


def test_estimate_leaves_out_a_pr_whose_final_check_failed():
    failed = [dict(check(600, 700, 'FAILURE', name='optional'), __typename='CheckRun')]
    with pytest.raises(ValueError, match='not green on final commit'):
        module().measure_pr(pr(extra_contexts=failed), None)


def test_estimate_needs_the_complete_final_commit_check_list():
    p = pr()
    p['head']['nodes'][0]['commit']['statusCheckRollup']['contexts']['pageInfo']['hasNextPage'] = True
    with pytest.raises(ValueError, match='truncated'):
        module().measure_pr(p, None)
    p = pr()
    p['head']['nodes'][0]['commit']['statusCheckRollup'] = None
    with pytest.raises(ValueError, match='final commit'):
        module().measure_pr(p, None)


def _findings(tmp_path, basis, status='measured'):
    import json
    path = tmp_path / 'findings.json'
    path.write_text(json.dumps({'pr_lifecycle': {'status': status, 'basis': basis}}))
    return path


def _block(basis):
    shares = {k: dict(median=.1, p90=.2) for k in ('ci_running', 'red_waiting', 'green_waiting', 'everything_else')}
    shares['final_commit_ci'] = dict(median=.05, p90=.1)
    data = dict(status='measured', sample_size=12, sampled=12, excluded={}, shares=shares, basis=basis)
    return '# t\n\n' + module().render(data) + '\n| Repository | x |\n'


def test_verify_report_requires_the_estimate_label_exactly_on_the_fallback_basis(tmp_path):
    vr = _verify()
    fallback, required = _block('all-final-commit-checks'), _block('required')
    assert ESTIMATE in fallback and ESTIMATE not in required
    assert vr.check_pr_lifecycle_block(fallback, _findings(tmp_path, 'all-final-commit-checks')).ok
    assert vr.check_pr_lifecycle_block(required, _findings(tmp_path, 'required')).ok
    unlabelled = fallback.replace(ESTIMATE, '')
    assert not vr.check_pr_lifecycle_block(unlabelled, _findings(tmp_path, 'all-final-commit-checks')).ok
    assert not vr.check_pr_lifecycle_block(fallback, _findings(tmp_path, 'required')).ok
    assert not vr.check_pr_lifecycle_block(fallback, _findings(tmp_path, None)).ok
    assert 'check_pr_lifecycle_block(report, findings_path),' in Path(vr.__file__).read_text()


# --- Decision 4: green waiting covers every review round ---

def test_green_on_an_earlier_commit_counts_until_the_next_commit():
    # Green on A for 10 h, then B goes green and merges an hour later: 11 h, not 1 h.
    p = rounds([('a', 0, [check(0, H)]), ('b', 11*H, [check(11*H, 12*H)])], 13*H)
    row = module().measure_pr(p, ['test'])
    assert seconds(row, 'green_waiting', p) == 11*H
    assert seconds(row, 'final_commit_ci', p) == H


def test_green_round_interrupted_by_a_red_commit_then_green_again():
    p = rounds([('a', 0, [check(0, H)]), ('b', 5*H, [check(5*H, 6*H, 'FAILURE')]),
                ('c', 8*H, [check(8*H, 9*H)])], 10*H)
    row = module().measure_pr(p, ['test'])
    assert seconds(row, 'green_waiting', p) == 5*H
    assert seconds(row, 'red_waiting', p) == 2*H
    assert seconds(row, 'ci_running', p) == 3*H


def test_draft_inside_an_earlier_green_round_is_excluded():
    draft = [{'__typename': 'ConvertToDraftEvent', 'createdAt': ts(3*H)},
             {'__typename': 'ReadyForReviewEvent', 'createdAt': ts(5*H)}]
    p = rounds([('a', 0, [check(0, H)]), ('b', 11*H, [check(11*H, 12*H)])], 13*H, timeline=draft)
    row = module().measure_pr(p, ['test'])
    assert seconds(row, 'green_waiting', p) == 9*H
    assert seconds(row, 'everything_else', p) == 2*H


def test_running_then_red_outrank_an_earlier_green_round():
    # A passes its required check at 1 h; an optional job runs to 3 h, another fails at
    # 5 h. Running wins 1-3 h and 4-5 h, red wins 5-11 h, green keeps 3-4 h, plus B.
    p = rounds([('a', 0, [check(0, H), check(0, 3*H, name='lint'), check(4*H, 5*H, 'FAILURE', name='docs')]),
                ('b', 11*H, [check(11*H, 12*H)])], 13*H)
    row = module().measure_pr(p, ['test'])
    assert {k: seconds(row, k, p) for k in ('ci_running', 'red_waiting', 'green_waiting', 'everything_else')} == \
        dict(ci_running=5*H, red_waiting=6*H, green_waiting=2*H, everything_else=0)


def test_intermediate_commit_without_its_required_checks_adds_no_green():
    # The middle commit has no readable required check: it is the latest commit from
    # 5 h to 11 h but adds no green time; A's and B's complete rounds still count.
    for middle in ([], [check(5*H, 6*H, name='lint')]):
        p = rounds([('a', 0, [check(0, H)]), ('m', 5*H, middle), ('b', 11*H, [check(11*H, 12*H)])], 13*H)
        row = module().measure_pr(p, ['test'])
        assert seconds(row, 'green_waiting', p) == 5*H


def test_earlier_round_needs_every_required_check_on_that_commit():
    # A required commit status is only read on the final commit, so earlier rounds
    # cannot prove it passed and stay out of green.
    status = dict(__typename='StatusContext', context='preview', state='SUCCESS', createdAt=ts(12*H))
    p = rounds([('a', 0, [check(0, H)]), ('b', 11*H, [check(11*H, 12*H)])], 13*H, extra_contexts=[status])
    row = module().measure_pr(p, ['test', 'preview'])
    assert seconds(row, 'green_waiting', p) == H


def test_estimate_basis_applies_to_every_round():
    # With every final-commit check treated as required, an earlier commit is green
    # only when those checks and all of its own completed checks passed.
    final = [check(11*H, 12*H), check(11*H, 12*H, name='lint')]
    p = rounds([('a', 0, [check(0, H), check(0, 2*H, name='lint')]), ('b', 11*H, final)], 13*H)
    assert seconds(module().measure_pr(p, None), 'green_waiting', p) == 10*H
    p = rounds([('a', 0, [check(0, H)]), ('b', 11*H, final)], 13*H)
    assert seconds(module().measure_pr(p, None), 'green_waiting', p) == H
    p = rounds([('a', 0, [check(0, H), check(0, H, name='lint'), check(0, H, 'CANCELLED', name='extra')]),
                ('b', 11*H, final)], 13*H)
    assert seconds(module().measure_pr(p, None), 'green_waiting', p) == H


def test_incomplete_final_commit_data_excludes_the_pr_and_counts_it():
    good = rounds([('a', 0, [check(0, H)]), ('b', 11*H, [check(11*H, 12*H)])], 13*H)
    missing = rounds([('a', 0, [check(0, H)]), ('b', 11*H, [check(11*H, 12*H, name='lint')])], 13*H)
    result = module().collect(paged([good for _ in range(10)], [missing]), 'sample/project', ['test'])
    assert result['sample_size'] == 10 and result['excluded'] == {'required checks missing on final commit': 1}
    assert result['shares']['green_waiting']['median'] == pytest.approx(11/13)


def test_block_says_green_waiting_covers_every_review_round():
    text = module().render(module().collect(paged([pr() for _ in range(10)]), 'sample/project', ['test']))
    assert 'every review round' in text


def test_round_with_truncated_or_missing_job_data_adds_no_green():
    m = module()
    complete = commit(0, [check(0, H)], 'a')['commit']
    assert m._round_green_at(complete, {'test'}, False) == datetime.fromisoformat(ts(H)).timestamp()
    truncated = commit(0, [check(0, H)], 'a')['commit']
    truncated['checkSuites']['nodes'][0]['checkRuns']['pageInfo']['hasNextPage'] = True
    assert m._round_green_at(truncated, {'test'}, False) is None
    assert m._round_green_at(dict(complete, checkSuites=None), {'test'}, False) is None


def test_round_turns_green_when_its_last_required_check_completes():
    # A required job skipped late (its `needs:` failed to apply) still completes last;
    # skips are zero-length, so running time does not mask the difference.
    p = rounds([('a', 0, [check(0, H), check(3*H, 3*H, 'SKIPPED', name='deploy')]),
                ('b', 11*H, [check(11*H, 12*H), check(12*H, 12*H, 'SKIPPED', name='deploy')])], 13*H)
    assert seconds(module().measure_pr(p, ['test', 'deploy']), 'green_waiting', p) == 9*H


def test_round_green_starts_no_earlier_than_the_pr_opened():
    p = rounds([('a', -5*H, [check(-5*H, -4*H)]), ('b', 3*H, [check(3*H, 4*H)])], 5*H)
    assert seconds(module().measure_pr(p, ['test']), 'green_waiting', p) == 4*H


def test_pending_rerun_of_a_required_check_keeps_the_final_commit_not_green():
    rerun = dict(name='test', startedAt=ts(700), completedAt=None, conclusion=None, __typename='CheckRun')
    with pytest.raises(ValueError, match='not green on final commit'):
        module().measure_pr(pr(extra_contexts=[rerun]), ['test'])


def test_skipped_or_neutral_required_check_counts_as_passed():
    extra = [dict(check(600, 700, 'SKIPPED', name='gate'), __typename='CheckRun'),
             dict(check(600, 650, 'NEUTRAL', name='scan'), __typename='CheckRun')]
    assert module().measure_pr(pr(extra_contexts=extra), ['test', 'gate', 'scan'])['green_waiting'] == .3


def test_estimate_with_nothing_completed_on_the_final_commit_names_the_reason():
    p = pr()
    p['head'] = head('b', [dict(check(500, 600, 'SKIPPED'), __typename='CheckRun')])
    with pytest.raises(ValueError, match='^no completed checks on final commit$'):
        module().measure_pr(p, None)


def test_query_reads_whether_the_final_commit_check_list_is_complete():
    # The estimate refuses a merged head whose check list it cannot prove complete,
    # so the query must ask GitHub whether that list has another page.
    query = module()._query('sample/project', None)
    assert 'statusCheckRollup { contexts(first: 100) { pageInfo {hasNextPage} nodes {' in query


def test_verify_report_rejects_a_missing_basis_and_a_label_on_a_not_measured_block(tmp_path):
    vr = _verify()
    assert not vr.check_pr_lifecycle_block(_block(None), _findings(tmp_path, None)).ok
    not_measured = "**Where your PRs' time goes**\n\n" + ESTIMATE + "\nnot measured: query 1 failed\n"
    assert not vr.check_pr_lifecycle_block(not_measured).ok


# --- required checks that no GitHub Actions job provides ---

def _status(name, at, state='SUCCESS'):
    return dict(context=name, createdAt=ts(at), state=state)


def _merged_with_statuses(*statuses, merge=5000):
    p = rounds([('b', 0, [check(100, 665)])], merge)
    p['head']['nodes'][0]['commit']['status'] = dict(contexts=list(statuses))
    return p


def _collect(prs, required, known):
    page = connection(prs)
    return module().collect(
        lambda _q: dict(data=dict(repository=dict(pullRequests=page))), 'o/r', required, known=known)


def test_required_statuses_outside_actions_are_timed_even_with_partly_unreadable_rules():
    """A 9m job, and required e2e statuses that pass at about 39m."""
    prs = [_merged_with_statuses(_status('enterprise', 1300), _status('e2e', 2440 + i))
           for i in range(10)]
    data = _collect(prs, None, ['test', 'enterprise', 'e2e'])
    assert data['outside_actions'] == dict(
        names=['e2e', 'enterprise'], prs=10, median_s=2344.5, p90_s=2348.0, usually_last='e2e')


@pytest.mark.parametrize('prs', [
    [_merged_with_statuses(_status('e2e', 2440)) for _ in range(9)],
    [_merged_with_statuses(_status('e2e', 2440, 'PENDING')) for _ in range(10)],
    [_merged_with_statuses(_status('e2e', 6000)) for _ in range(10)],  # only after the merge
    [_merged_with_statuses() for _ in range(10)],
])
def test_an_unproved_outside_wait_is_not_stated(prs):
    assert 'outside_actions' not in _collect(prs, None, ['test', 'e2e'])


def test_a_required_actions_job_is_never_called_outside_actions():
    assert 'outside_actions' not in _collect([_merged_with_statuses() for _ in range(10)], ['test'], ['test'])


def _outside_doc(median_s):
    import test_blocking_path as tbp
    doc = tbp._doc_one_pole()
    doc['pr_critical_path']['required_checks_unobservable'] = ['e2e']
    if median_s:
        doc['pr_lifecycle'] = dict(status='not measured', reason='x', outside_actions=dict(
            names=['e2e'], prs=12, median_s=median_s, p90_s=median_s + 60, usually_last='e2e'))
    return doc


def test_the_report_leads_with_a_longer_outside_wait_and_the_verifier_requires_it(tmp_path):
    import json
    import blocking_path
    vr = _verify()
    doc = _outside_doc(23400)
    report = blocking_path.render(doc)
    lead = 'Required checks that are not GitHub Actions jobs last passed 390m 00s after the final'
    assert report.index(lead) < report.index('**Bottom line.**')
    path = tmp_path / 'f.json'
    path.write_text(json.dumps(doc))
    assert vr.check_pr_lifecycle_block(report, path).ok
    assert not vr.check_pr_lifecycle_block(report.replace(lead, ''), path).ok
    for unsupported in (1, None):
        doc['pr_lifecycle']['outside_actions']['median_s'] = unsupported
        path.write_text(json.dumps(doc))
        assert not vr.check_pr_lifecycle_block(report, path).ok


def test_an_untimed_outside_check_says_the_wait_can_be_longer_and_a_short_one_is_quiet():
    import blocking_path
    assert 'The merge wait can be longer than this report' in blocking_path.render(_outside_doc(None))
    quiet = blocking_path.render(_outside_doc(1))
    assert 'Required checks that are not GitHub Actions jobs' not in quiet
    assert 'can be longer than' not in quiet
    assert 'The merge wait can be longer' not in quiet


def test_an_untimed_check_is_named_beside_the_timed_ones():
    import blocking_path
    doc = _outside_doc(23400)
    doc['pr_critical_path'].update(required_checks_unobservable=['e2e', 'cla'],
                                   required_checks_repo_published=['all-ci'])
    assert 'Not timed: `cla`, `all-ci`.' in blocking_path.render(doc)
    doc['pr_lifecycle']['outside_actions']['median_s'] = 1
    quiet = blocking_path.render(doc)
    assert '`cla`, `all-ci` must pass before a merge, but are not among the GitHub Actions' in quiet


def test_an_outside_wait_never_starts_before_the_pr_was_open_and_ready():
    prs = [_merged_with_statuses(_status('e2e', 2440)) for _ in range(10)]
    for p in prs:
        p['createdAt'] = ts(1000)
    assert _collect(prs, None, ['e2e'])['outside_actions']['median_s'] == 1440
    for p in prs:
        p['timelineItems']['nodes'].append(
            dict(__typename='ReadyForReviewEvent', createdAt=ts(2000)))
    assert _collect(prs, None, ['e2e'])['outside_actions']['median_s'] == 440


def test_only_a_clearly_later_outside_wait_leads(tmp_path):
    import json
    import blocking_path
    vr = _verify()
    wait, _ = vr._vr_headline_merge_dur_s(blocking_path.render(_outside_doc(None)), None)
    gap = max(60, wait * .1)
    for median_s, leads in ((wait + gap - 5, False), (wait + gap + 5, True)):
        doc = _outside_doc(median_s)
        doc['pr_critical_path']['gate_kind'] = 'pr_floor_fallback'
        report = blocking_path.render(doc)
        assert ('not GitHub Actions jobs last passed' in report) is leads
        assert ("the work that sets the developer's merge" in report) is not leads
        path = tmp_path / 'f.json'
        path.write_text(json.dumps(doc))
        assert vr.check_pr_lifecycle_block(report, path).ok


def test_a_rarely_seen_check_does_not_hide_the_time_of_the_others():
    prs = [_merged_with_statuses(_status('e2e', 2440)) for _ in range(9)]
    prs.append(_merged_with_statuses(_status('e2e', 2440), _status('rare', 3000)))
    outside = _collect(prs, None, ['e2e', 'rare'])['outside_actions']
    assert (outside['names'], outside['rare'], outside['median_s']) == (['e2e'], ['rare'], 2340)


def test_statuses_are_timed_when_the_job_lists_are_cut_off_by_the_page_size():
    prs = [_merged_with_statuses(_status('e2e', 2440)) for _ in range(10)]
    for p in prs:
        suites = p['commits']['nodes'][-1]['commit']['checkSuites']
        suites['pageInfo']['hasNextPage'] = True
        suites['nodes'][0]['checkRuns']['pageInfo']['hasNextPage'] = True
        p['commits']['pageInfo']['hasNextPage'] = True
    assert _collect(prs, None, ['e2e'])['outside_actions']['median_s'] == 2340


def test_a_queue_before_the_first_job_does_not_hide_a_later_check():
    import blocking_path
    doc = _outside_doc(2340)
    doc['pr_critical_path']['commit_wall_clock'] = dict(p50_s=3000)
    assert 'not GitHub Actions jobs last passed 39m 00s' in blocking_path.render(doc)


def test_the_verifier_requires_the_untimed_warning(tmp_path):
    import json
    import blocking_path
    doc = _outside_doc(None)
    report = blocking_path.render(doc)
    path = tmp_path / 'f.json'
    path.write_text(json.dumps(doc))
    vr = _verify()
    assert vr.check_pr_lifecycle_block(report, path).ok
    assert not vr.check_pr_lifecycle_block(
        report.replace('The merge wait can be longer', ''), path).ok
