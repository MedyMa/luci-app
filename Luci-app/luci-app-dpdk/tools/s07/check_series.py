#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Compare four preplanned lab phases. Only read independent normalized exports."""
import stat
import argparse
import json
from pathlib import Path
from check_delivery import instrument, need, number, token, validate, read

PHASES = (('control','control'),('dual','dual'),('blocked','blocked'),('recovery','dual'))
ROLES = ('source','primary','secondary')


def timing(rows):
    gaps = sorted(y[1]-x[1] for x,y in zip(rows,rows[1:]))
    need(gaps and gaps[0]>0, 'timing unresolved')
    return dict(span_ns=rows[-1][1]-rows[0][1], max_gap_ns=gaps[-1],
                p99_gap_ns=gaps[(len(gaps)*99-1)//100])


def evaluate(plan, streams):
    need(type(plan) is dict and set(plan)=={'count','size','challenges','instruments','limits'},
         'external series plan required')
    challenges=plan['challenges']
    need(type(challenges) is dict and set(challenges)==dict(PHASES).keys() and
         all(map(token,challenges.values())) and len(set(challenges.values()))==4,
         'distinct per-phase challenges required')
    ids=plan['instruments']
    need(type(ids) is dict and set(ids)==set(ROLES) and all(map(token,ids.values())) and
         len(set(ids.values()))==3,'distinct instruments required')
    limits=plan['limits']
    need(type(limits) is dict and set(limits)=={'offered_span_ppm','primary_span_ppm',
         'primary_max_gap_ns','primary_p99_gap_ns'} and all(map(number,limits.values()))
         and max(limits['offered_span_ppm'],limits['primary_span_ppm'])<=1000000
         and 0<limits['primary_p99_gap_ns']<=limits['primary_max_gap_ns'],'invalid predeclared bounds')
    need(set(streams)==dict(PHASES).keys(),'incomplete phases')
    last={}
    seen=set()
    phases={}
    for label,phase in PHASES:
        records=streams[label]
        current=dict(count=plan['count'],size=plan['size'],phase=phase,challenge=challenges[label])
        result=validate(current,records)
        for item in records:
            role=item['role']
            need(item['capture_id']==ids[role],'role reassigned')
            need(item['start_ns']>last.get(role,-1),'overlap or clock reset')
            need(item['raw_sha256'] not in seen,'stale capture')
            seen.add(item['raw_sha256'])
            last[role]=item['end_ns']
        if label=='blocked':
            need(not result['secondary_complete'],'no observed secondary impairment')
        stats={t['role']:timing(t['rows']) for t in records if t['role']!='secondary' or label!='blocked'}
        if label=='control':
            control=stats
        # Compare durations on the same local instrument. No clock subtraction across hosts.
        for role,k in [('source','offered_span_ppm'),('primary','primary_span_ppm')]:
            ref=control[role]['span_ns']
            drift=stats[role]['span_ns']-ref
            drift=abs(drift)
            need(drift*1000000<=limits[k]*ref, role+' span outside plan')
        for metric in ('max_gap_ns','p99_gap_ns'):
            need(stats['primary'][metric]<=limits['primary_'+metric],metric+' outside plan')
        phases[label]=dict(timing=stats, counts=result['counts'],
                           raw_sha256={t['role']:t['raw_sha256'] for t in records})
    return dict(phases=phases, observed_primary_sequence_complete=True,
                control_secondary_observed=False, independent_receivers_verified=False,
                observed_primary_timing_within_plan=True, hardware_fork_verified=False,
                independent_dma_verified=False, actual_stall_verified=False, latency_verified=False,
                original_unaffected_verified=False, provenance_authenticated=False,
                capture_freshness_authenticated=False)


def regular(path):
    need(stat.S_ISREG(path.lstat().st_mode), 'regular instrument export required')
    return path


def compare(root):
    plan=read(regular(root/'plan.json'))
    streams={}
    for label,phase in PHASES:
        folder=root/label
        need(stat.S_ISDIR(folder.lstat().st_mode), 'missing or redirected phase')
        roles=ROLES[:2] if phase=='control' else ROLES
        need({f.name for f in folder.glob('*.jsonl')}=={r+'.jsonl' for r in roles},'unexpected instrument')
        streams[label]=[instrument(regular(folder/(r+'.jsonl'))) for r in roles]
    return evaluate(plan,streams)


if __name__=='__main__':
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('folder',type=Path)
    args=ap.parse_args()
    try:
        print(json.dumps(compare(args.folder),separators=(',',':')))
    except (KeyError,OSError,ValueError,TypeError,RecursionError) as e:
        ap.exit(2,'Rejected: '+str(e)+'\n')
