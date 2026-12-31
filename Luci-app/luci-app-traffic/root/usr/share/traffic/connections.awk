# One collector scan supplies attribution deltas and bounded quality metadata.
# Optional final CT records recover connections between live snapshots.
function uint(s) { return s ~ /^[0-9]+$/ && length(s)<=20 && (length(s)<20 || ("x" s)<="x18446744073709551615") }
function cmp(a,b) { if(length(a)!=length(b))return length(a)>length(b)?1:-1; return ("x" a)==("x" b)?0:(("x" a)>("x" b)?1:-1) }
function subtract(a,b,    i,j,v,borrow,out,order) {
    # Subtract decimal strings before converting the small interval to double.
    order=cmp(a,b)
    if(order<0)return -1
    if(!order)return "0"
    borrow=0; out=""; j=length(b)
    for(i=length(a);i>0;i--) { v=substr(a,i,1)-(j>0?substr(b,j--,1):0)-borrow; borrow=v<0; if(borrow)v+=10; out=v out }
    sub(/^0+/, "", out)
    return out=="" ? "0" : out
}
function diff(a,b) {
    # Prefix both strings: numeric equality rounds distinct u64 counters.
    if(("x" a)==("x" b))return 0
    # Only the delta is numeric. Both inputs fit exactly below 16 digits.
    if(length(a)<=15 && length(b)<=15 && dec(a) && dec(b))return a-b
    return subtract(a,b)+0
}
function dec(s) {
    return s ~ /^(0|[1-9][0-9]*)$/ && (length(s)<20 || (length(s)==20 && ("x" s)<="x18446744073709551615"))
}
function fits(total,sw,ppe) {
    if(!dec(total) || !dec(sw) || !dec(ppe))return 0
    if(length(total)<=15 && length(sw)<=15 && length(ppe)<=15)return total-sw>=ppe+0
    return cmp(total,sw)>=0 && cmp(subtract(total,sw),ppe)>=0
}
# Keep source attribution strictly inside CT. A late PPE write belongs to
# the window that received the credit. A missing proof is never software.
function split_credit(valid_id,    prior,x,s1,s2,h1,h2,good) {
    sw1=sw2=hw1=hw2=0
    if(!fields_src && !(key in tags))return
    if(fields_src!=5 || srcver!="1" || nids!=1 || nzones>1 || id=="0" || !valid_id ||
       nt!=2 || npt!=2 || !fits(b1,so,ho) || !fits(b2,sr,hr) || stale) {
        delete tags[key]; rejected++; return
    }
    tagged++
    # Only bypass the delta checks on an entirely unchanged credit.
    # A late PPE write on an idle flow must still be reconciled.
    if(!d1 && !d2 && (key in tags) && tags[key]==(so ":" sr ":" ho ":" hr))return
    prior=tags[key]
    good=source_window && (!(key in prev1) || when[key]==previous_mono || (key in observed))
    if(!(key in prev1) && cmp(id,high)>0 && have_tags && !migration)prior="0:0:0:0"
    tags[key]=so ":" sr ":" ho ":" hr
    if(!good || split(prior,x,":")!=4)return
    if((key in prev1) && (oldmode[key]!=mode || !fits(prev1[key],x[1],x[3]) || !fits(prev2[key],x[2],x[4])))return
    s1=diff(so,x[1]); s2=diff(sr,x[2]); h1=diff(ho,x[3]); h2=diff(hr,x[4])
    if(s1<0 || s2<0 || h1<0 || h2<0 || d1>=9007199254740992 || d2>=9007199254740992 ||
       s1+h1>d1 || s2+h2>d2) {
        delete tags[key]; rejected++; return
    }
    sw1=s1; sw2=s2; hw1=h1; hw2=h2
}
function source_status(    coverage) {
    if(observed_bytes>=9007199254740992) {
        printf "\"ct_sources\":{\"schema\":1,\"coverage\":\"unsafe_integer\"}," > status
        return
    }
    coverage=!tagged?"unavailable":(!clean || !source_window || rejected || other1+other2?"partial":"observed")
    printf "\"ct_sources\":{\"schema\":1,\"coverage\":\"%s\",\"rejected\":%.0f,",coverage,rejected > status
    printf "\"orig\":{\"software\":%.0f,\"ppe_written\":%.0f,\"unknown\":%.0f},",soft1,hard1,other1 > status
    printf "\"reply\":{\"software\":%.0f,\"ppe_written\":%.0f,\"unknown\":%.0f}},",soft2,hard2,other2 > status
}
# The same live file can be replayed after its terminal row was consumed.
# Keep a bounded identity record alongside the existing closed cursor. Older
# readers use just field 2. Do not advance a global traffic_id floor here:
# other, longer-lived connections can have smaller IDs.
function closed_key() {
    return id "|" $1 "|" $4 "|" src "|" dst "|" zone "|" (($4==6 || $4==17)?sport "|" dport:"|")
}
function restore_closed(n,    i,v,t,stamp) {
    if(have_cursor || n>4098) { bad=1; return }
    cursor=f[2]+0; have_cursor=1
    closed_line=line; oldest=cursor
    for(i=3;i<=n;i++) {
        # A single literal split checks the shape for every protocol. Keep
        # the packed row so a cursor advance need not reformat the whole ring.
        if(split(f[i],v,"|")!=9 || !dec(v[1]) || !dec(v[2]) || !proto_num(v[4])) { bad=1; return }
        stamp=v[1]+0; t="id:" v[2]
        if(stamp>cursor || cursor-stamp>=4096 || (t in retired)) { bad=1; return }
        retired[t]=f[i]; closed_at[t]=stamp
        if(stamp<oldest)oldest=stamp
    }
}
function save_closed(    current,t,bound,forgotten) {
    current=ring?ring_seq:cursor
    bound=ring?capacity:4096
    # An idle ring can still hold thousands of records. Reuse the validated
    # row only if neither the cursor nor the retention boundary changed it.
    if(have_cursor && current==cursor && oldest>current-bound && !received) {
        print closed_line > newst
        return
    }
    printf "@closed\t%.0f",current > newst
    for(t in retired) {
        if(closed_at[t]>current-bound)
            printf "\t%s",retired[t] > newst
        else {
            # Same policy as an evicted live baseline. A stale snapshot
            # cannot re-bill a retired lifetime after the ring wraps.
            # Smaller IDs with retained baselines still get their deltas.
            forgotten=substr(t,4)
            if(cmp(forgotten,floor_id)>0)floor_id=forgotten
        }
    }
    printf "\n" > newst
}
function number(n) { return sprintf("%.0f",n) }
function keyid(k, v) { v=k; if(v!~/[|]id:/)return ""; sub(/^.*[|]id:/,"",v); return v }
# The vendor terminal ring exports the numeric protocol but drops
# non-TCP/UDP names and ports. Join only a verified CT lifetime in the
# original zone. A reused tuple, a different protocol or a different
# endpoint must never inherit this baseline.
function proto_num(v) { return v~/^(0|[1-9][0-9]?[0-9]?)$/ && v+0<=255 }
# The live vendor ABI uses "unknown" for every other IP protocol.
# Field 11 preserves the number for these rows without changing the
# public tuple, source tags (9), or confirmed original-zone zero (10).
function remember_terminal(k,    f,n,z) {
    n=split(k,f,"[|]")
    if(n!=8 || f[8]!~/^id:[1-9][0-9]*$/ || f[2]=="tcp" || f[2]=="udp")return
    z=f[1] "|" (f[2] in lossy?lossy[f[2]]:"*") "|" f[3] "|" f[5] "|" f[7] "|" f[8]
    if(z in terminal && terminal[z]!=k)terminal[z]=""
    else terminal[z]=k
}
# An older generic baseline has no number. Only the same unique kernel
# traffic_id, family, original addresses and portless generic ABI can
# recover it. Do not guess a protocol name from the terminal record.
function generic_match(k,f,    tagged) {
    tagged=(k in ipnum)
    if(!proto_num($4) || f[4]!="" || f[6]!="" || sport!="" || dport!="" ||
       (!tagged && f[2]!="unknown") || (tagged && ipnum[k]!="p:" $4) ||
       (f[2]=="unknown" && $4 in named) ||
       (proto!="unknown" && proto!=f[2] && f[2]!="unknown")) { bad=1; return 0 }
    return 1
}
# Schema 2 originally folded zone-orig into zero. The terminal ring
# exports nf_ct_zone_id(..., IP_CT_DIR_ORIGINAL) as plain zone=.
# Index only unmarked historical zeros. Field 9 belongs to source tags.
function index_zero(k,    lifetime) {
    lifetime="id:" keyid(k)
    if(lifetime in zeros)zeros[lifetime]=""
    else zeros[lifetime]=k
}
function migrate_zero(    old,f,lifetime,exact) {
    lifetime="id:" id
    if(!(lifetime in zeros))return
    old=zeros[lifetime]
    if(old=="") { bad=1; return }
    if(!(old in prev1) || old in observed || split(old,f,"[|]")!=8 ||
       f[1]!=$1 || f[3]!=src || f[5]!=dst || f[7]!="z:0" || f[8]!=lifetime)return
    if(!(f[2] in protocol)) {
        if(!generic_match(old,f))return
        proto=f[2]
    } else if((seq || $4==50 || $4==51) && proto=="unknown" && sport=="" && dport=="") {
        if(!(f[2] in lossy) || ("p" lossy[f[2]])!=("p" $4))return
        proto=f[2]; sport=f[4]; dport=f[6]
    } else if(!(proto in protocol) || ("p" protocol[proto])!=("p" $4) ||
              f[2]!=proto || ("p" f[4])!=("p" sport) || ("p" f[6])!=("p" dport))return

    exact=$1 "|" proto "|" src "|" sport "|" dst "|" dport suffix
    # A downgrade can leave both keys. Keep the per-direction high
    # watermarks, never sum them or infer a source across two baselines.
    if(exact in ipnum && ipnum[exact]!="p:" $4) { bad=1; return }
    if(exact in prev1) {
        if(oldmode[old]!=oldmode[exact]) { bad=1; return }
        if(cmp(prev1[old],prev1[exact])>0)prev1[exact]=prev1[old]
        if(cmp(prev2[old],prev2[exact])>0)prev2[exact]=prev2[old]
        if(cmp(pp1[old],pp1[exact])>0)pp1[exact]=pp1[old]
        if(cmp(pp2[old],pp2[exact])>0)pp2[exact]=pp2[old]
        if(when[old]>when[exact])when[exact]=when[old]
        if(activity[old]>activity[exact])activity[exact]=activity[old]
        delete tags[exact]
    } else {
        prev1[exact]=prev1[old]; prev2[exact]=prev2[old]
        pp1[exact]=pp1[old]; pp2[exact]=pp2[old]
        oldmode[exact]=oldmode[old]; when[exact]=when[old]; activity[exact]=activity[old]
        if(old in tags)tags[exact]=tags[old]
    }
    delete prev1[old]; delete zeros[lifetime]
}
function save(k,    confirmed,extra) {
    confirmed=k~/[|]z:0[|]id:[1-9][0-9]*$/ && ((k in observed) || !(("id:" keyid(k)) in zeros))
    extra=(k in tags?tags[k]:"")
    if(k in ipnum)extra="\t" extra "\t" (confirmed?"z0":"") "\t" ipnum[k]
    else if(confirmed)extra="\t" extra "\tz0"
    else if(extra!="")extra="\t" extra
    printf "%s\t%s\t%s\t%s\t%s\t%.0f\t%.0f\t%s%s\n",k,prev1[k],prev2[k],pp1[k],pp2[k],when[k],activity[k],oldmode[k],extra > newst
    saved++
}
BEGIN {
    fields=split("src dst sport dport bytes packets bytes_total packets_total traffic_id zone zone-orig ct_src sw_orig sw_reply ppe_orig ppe_reply closed_seq",names," ")
    for(i=1;i<=fields;i++)tracked[names[i]]=1
    lossy["icmp"]=1; lossy["icmpv6"]=58; lossy["gre"]=47
    lossy["dccp"]=33; lossy["sctp"]=132; lossy["udplite"]=136
    protocol["tcp"]=6; protocol["udp"]=17
    for(i in lossy)protocol[i]=lossy[i]
    for(i in protocol)named[protocol[i]]=i
    # Some snapshots spell out ESP and AH. The vendor kernel prints
    # "unknown" for both, so these are aliases, not mandatory names.
    protocol["esp"]=lossy["esp"]=50; protocol["ah"]=lossy["ah"]=51
    while((getline line<state)>0) {
        nfstate=split(line,f,"\t")
        if(f[1]=="@schema") { version=f[2] }
        else if(f[1]=="@sources") { high=f[2]; have_tags=dec(high) }
        else if(f[1]=="@gaps") { old_gaps=f[2]+0 }
        else if(f[1]=="@floor") { floor_id=f[2] }
        else if(f[1]=="@closed")restore_closed(nfstate)
        else if(f[1]=="@clean") { prior_clean=f[2]=="1" }
        else if(f[1]=="@sample") { previous_mono=f[2]+0; have_sample=1 }
        else if(f[1]!="") {
            prev1[f[1]]=f[2]; prev2[f[1]]=f[3]; pp1[f[1]]=f[4]; pp2[f[1]]=f[5]
            when[f[1]]=f[6]+0; activity[f[1]]=f[7]+0; oldmode[f[1]]=f[8]
            if(f[11]!="") {
                if(f[11]!~/^p:/ || !proto_num(substr(f[11],3)))bad=1
                ipnum[f[1]]=f[11]
            }
            if(f[10]=="" && f[1]~/[|]z:0[|]id:[1-9][0-9]*$/ && f[8]~/^total:/)index_zero(f[1])
            if(f[1]!~/[|](tcp|udp)[|]/)remember_terminal(f[1])
            if(f[9]!="")tags[f[1]]=f[9]
            have_sample=1; old_entries++
            if(old_entries>65536) { bad=1; break }
        }
    }
    close(state)
    current_gaps=old_gaps
    migration=old_entries>0&&version!="2"
    if(!uint(floor_id))floor_id="0"
    nself=split(selfip,selves," "); for(i=1;i<=nself;i++)if(selves[i]!="")self[selves[i]]=1
    sample_dt=previous_mono>0?mono-previous_mono:0
    max_id=have_tags?high:"0"
    source_window=contiguous && prior_clean && sample_dt>0 && sample_dt<=(2*poll_interval+5)*1000
}
/^schema=/ {
    # Only the dedicated last input may short-read a descending snapshot.
    # Require its explicit order marker and a gap counter before trusting it.
    if(ring) { bad=1; next }
    descending=(recent!="" && FILENAME==recent)
    if(descending) {
        if($0 !~ /^schema=1 sequence=[0-9]+ capacity=[0-9]+ scope=init_net unit=ct_lifetime gaps=[0-9]+ order=desc$/) { bad=1; next }
    } else if($0 !~ /^schema=1 sequence=[0-9]+ capacity=[0-9]+ scope=init_net unit=ct_lifetime( gaps=[0-9]+)?$/) { bad=1; next }
    split($2,a,"="); ring_seq=a[2]+0; split($3,a,"="); capacity=a[2]+0
    if(capacity<1||capacity>4096||ring_seq<cursor) { bad=1; next }
    ring=1
    if(NF>=6) {
        split($6,a,"="); current_gaps=a[2]+0
        gap_events=have_cursor?current_gaps-old_gaps:0
        if(gap_events<0) { bad=1; next }
    }
    if(!have_cursor)cursor=ring_seq
    lost=ring_seq-capacity-cursor; if(lost<0)lost=0
    expected=ring_seq-cursor; if(expected>capacity)expected=capacity
    if(descending && !expected)exit
    next
}
# The kernel repeats the entire terminal ring, even when no connections
# closed. Bypass per-field decoding only for an unambiguous schema-1 replay.
# Extra identity, zone or sequence fields must still hit the strict parser.
ring && !descending && $6=="CLOSED" && $(NF-1) ~ /^closed_seq=[1-9][0-9]*$/ && substr($(NF-1),12)+0<=cursor {
    if ($0 ~ /^ipv[46] [0-9]+ (tcp|udp|unknown) [0-9]+ 0 CLOSED ((src|dst|sport|dport)=[0-9a-fA-F:.]+ )+(ct_src=1 sw_orig=[0-9]+ sw_reply=[0-9]+ ppe_orig=[0-9]+ ppe_reply=[0-9]+ )?traffic_id=[0-9]+ (packets_total=[0-9]+ bytes_total=[0-9]+ )+zone=[0-9]+ closed_seq=[0-9]+ closed_mono_ms=[0-9]+$/) next
}
{
    src=""; dst=""; sport=""; dport=""; rs=""; rd=""; rsp=""; rdp=""
    dirzone=0
    fields_src=nids=nzones=nseq=stale=0; srcver=so=sr=ho=hr=""
    nb=0; nt=0; np=0; npt=0; malformed=0; id=""; zone="0"; seq=0
    b1="0"; b2="0"; p1="0"; p2="0"; tb1=""; tb2=""; tp1=""; tp2=""
    for(i=1;i<=NF;i++) {
        # Avoid rebuilding an associative array for every token. Preserve
        # the strict duplicate and malformed-field checks on unusual input.
        t=$i; pos=index(t,"=")
        field=pos?substr(t,1,pos-1):t
        if(!(field in tracked))continue
        if(pos) {
            v=substr(t,pos+1); fields_t=2
            # Never rescue a numeric prefix after the native reader rejected
            # a torn field. Bad source tags only remove attribution proof.
            if(index(v,"=")) {
                fields_t=3
                if(field!~/^(ct_src|sw_orig|sw_reply|ppe_orig|ppe_reply)$/)malformed=1
            }
        } else {
            v=""; fields_t=1
        }
        if(field=="src") {
            if(src=="")src=v; else rs=v
            # TCP/UDP tuples in both live and terminal records. Preserve
            # per-field assignment even on partial or repeated tuples.
            if(i+3<=NF && index($(i+1),"dst=")==1 &&
               index($(i+2),"sport=")==1 && index($(i+3),"dport=")==1) {
                addr=substr($(i+1),5); sp=substr($(i+2),7); dp=substr($(i+3),7)
                if(!index(addr,"=") && !index(sp,"=") && !index(dp,"=")) {
                    if(dst=="")dst=addr; else rd=addr
                    if(sport=="")sport=sp; else rsp=sp
                    if(dport=="")dport=dp; else rdp=dp
                    i+=3
                }
            }
        }
        else if(field=="dst") { if(dst=="")dst=v; else rd=v }
        else if(field=="sport") { if(sport=="")sport=v; else rsp=v }
        else if(field=="dport") { if(dport=="")dport=v; else rdp=v }
        else if(field=="bytes") { if(!uint(v))malformed=1; if(++nb==1)b1=v; else b2=v }
        else if(field=="packets") {
            if(!uint(v))malformed=1
            if(++np==1)p1=v; else p2=v
            if(i<NF && index($(i+1),"bytes=")==1) {
                bytes=substr($(i+1),7)
                if(!index(bytes,"=")) {
                    if(!uint(bytes))malformed=1
                    if(++nb==1)b1=bytes; else b2=bytes
                    i++
                }
            }
        }
        else if(field=="traffic_id") {
            nids+=fields_t==2?1:2
            # Use the same canonical decimal lifetime as the native reader.
            # A padded ID or zone would give an existing flow a second key.
            if(!dec(v) || v=="0")malformed=1; else id=v
            # Both 25.12 views put the two lifetime pairs immediately after
            # the ID. Only consume a complete validated group. Any preceding
            # or following duplicates still reach the normal count checks.
            if(!nt && !npt && i+4<=NF &&
               index($(i+1),"packets_total=")==1 && index($(i+2),"bytes_total=")==1 &&
               index($(i+3),"packets_total=")==1 && index($(i+4),"bytes_total=")==1) {
                tp1=substr($(i+1),15); tb1=substr($(i+2),13)
                tp2=substr($(i+3),15); tb2=substr($(i+4),13)
                if(dec(tp1) && dec(tb1) && dec(tp2) && dec(tb2)) {
                    nt=npt=2; i+=4
                }
            }
        } else if(field=="bytes_total") { if(!dec(v))malformed=1; if(++nt==1)tb1=v; else tb2=v }
        else if(field=="packets_total") { if(!dec(v))malformed=1; if(++npt==1)tp1=v; else tp2=v }
        else if(field=="zone" || field=="zone-orig") {
            nzones+=fields_t==2?1:2
            if(!dec(v)||v+0>65535)malformed=1
            else { zone=v; dirzone=field=="zone-orig" }
        } else if(field=="closed_seq") {
            if(++nseq!=1 || fields_t!=2 || !dec(v) || v=="0")bad=1
            seq=v+0
        } else {
            # nf_ct_source_print writes four consecutive credits in both
            # views. fits() still checks the full decimal values and totals.
            if(t=="ct_src=1" && i+4<=NF &&
               index($(i+1),"sw_orig=")==1 && index($(i+2),"sw_reply=")==1 &&
               index($(i+3),"ppe_orig=")==1 && index($(i+4),"ppe_reply=")==1) {
                fields_src+=5; srcver="1"
                so=substr($(i+1),9); sr=substr($(i+2),10)
                ho=substr($(i+3),10); hr=substr($(i+4),11)
                i+=4; continue
            }
            fields_src+=fields_t==2?1:10
            if(field=="ct_src")srcver=v
            else if(field=="sw_orig")so=v
            else if(field=="sw_reply")sr=v
            else if(field=="ppe_orig")ho=v
            else hr=v
        }
    }
    if(nids>1 || nzones>1) { bad=1; next }
    if(descending && ($6!="CLOSED" || !seq || seq!=ring_seq-received)) { bad=1; exit }
    if(seq) {
        if(!ring||seq>ring_seq||id=="") { bad=1; next }
        if(seq<=cursor)next
        if(seen_seq[seq]++) { bad=1; next }
        received++
    }
    if(src!~/^[0-9a-fA-F:.]+$/||dst!~/^[0-9a-fA-F:.]+$/||length(src)>45||length(dst)>45||$3!~/^[a-z0-9_-]+$/) {
        if(seq)bad=1; else invalid++; next
    }
    # Closed records may use compact notation. Keep the same keys as live CT.
    if (index(src,":")) {
        if (lan6=="") missing6=1
        if (length(src)!=39) src=full6(src)
        if (length(dst)!=39) dst=full6(dst)
        if (rs!="" && length(rs)!=39) rs=full6(rs)
        if (rd!="" && length(rd)!=39) rd=full6(rd)
        if (src=="" || dst=="") { if(seq)bad=1; else invalid++; next }
    }
    if((nt&&nt!=2)||(npt&&npt!=2)||malformed||(!nt&&nb!=2)) {
        if(seq)bad=1; else invalid++; next
    }
    if(nt==2) { b1=tb1; b2=tb2; lifetime++ } else resettable++
    if(npt==2) { p1=tp1; p2=tp2; if(!seq)packet_lifetime++ }
    mode=(nt==2?"total":"reset") ":" (npt==2?"total":"reset")
    suffix="|z:" zone (id!=""?"|id:" id:"")
    proto=$3
    if(id!="" && nt==2 && (!proto_num($4) ||
       (proto in protocol && ("p:" protocol[proto])!="p:" $4))) { bad=1; next }
    if(seq && ((nt==2 && nzones!=1) || id!~/^[1-9][0-9]*$/ || nids!=1 ||
       (("id:" id) in zeros && (!nt || nzones!=1)) ||
       (proto=="unknown" && ($4==6 || $4==17 || sport!="" || dport!="")))) {
        bad=1; next
    }
    if(nids && nt==2) {
        life="id:" id
        if(life in retired) {
            if(seq || substr(retired[life],index(retired[life],"|")+1)!=closed_key())bad=1
            next
        }
        if(seq) { retired[life]=number(seq) "|" closed_key(); closed_at[life]=seq }
    }
    if(proto=="unknown" && sport=="" && dport=="" && (seq || $4==50 || $4==51)) {
        join_id=$1 "|" $4 "|" src "|" dst suffix
        if(join_id in terminal) {
            if(terminal[join_id]=="") { bad=1; next }
            split(terminal[join_id],prior_tuple,"[|]")
            proto=prior_tuple[2]; sport=prior_tuple[4]; dport=prior_tuple[6]
        }
    }
    if(nids==1 && nt==2 && (!(proto in protocol) || proto=="esp" || proto=="ah")) {
        generic_id=$1 "|*|" src "|" dst suffix
        if(generic_id in terminal) {
            prior=terminal[generic_id]
            if(prior=="" || split(prior,prior_tuple,"[|]")!=8 ||
               !generic_match(prior,prior_tuple)) { bad=1; next }
            proto=prior_tuple[2]
        }
    }
    if(!migration && (dirzone || seq) && zone!="0" && nzones==1 &&
       nids==1 && id~/^[1-9][0-9]*$/ && nt==2)migrate_zero()
    key=$1 "|" proto "|" src "|" sport "|" dst "|" dport suffix
    # The kernel allocates a unique traffic_id per lifetime. Reject a
    # torn scan before committing its cursor if one lifetime is presented
    # as two connections. Only compare after resolving lossy terminal keys.
    if(nids==1 && nt==2 && id!="0") {
        if(life in scanned && scanned[life]!=key) { bad=1; next }
        scanned[life]=key
    }
    if(!seq && nids==1 && nt==2 && !(proto in protocol)) {
        if(proto=="unknown" && $4 in named) { bad=1; next }
        ipnum[key]="p:" $4
    }
    if(!seq && proto!="tcp" && proto!="udp")remember_terminal(key)
    if(!seq&&(key in live))next
    if(!(key in observed)&&++observed_count>65536) { bad=1; exit 2 }
    # Packet baselines are persisted for compatibility and zone migration.
    # Only byte deltas feed the ledger and the transferring connection count.
    rate_ok=have_sample
    if(key in prev1) {
        if(oldmode[key]!=""&&oldmode[key]!=mode) { d1=0; d2=0; rate_ok=0 }
        else {
            d1=diff(b1,prev1[key]); d2=diff(b2,prev2[key])
            if(d1<0||d2<0) {
                # Keep each lifetime counter at its high-water mark. A stale
                # direction must not suppress progress in the other one.
                if(nt==2&&id!="") {
                    if(d1<0) { b1=prev1[key]; d1=0 }
                    if(d2<0) { b2=prev2[key]; d2=0 }
                } else {
                    if(d1<0)d1=b1+0
                    if(d2<0)d2=b2+0
                }
                rate_ok=0; resets++; stale=1
            }
        }
    } else {
        if(id=="")rate_ok=0
        if(migration||(id!=""&&cmp(id,floor_id)<=0)) {
            d1=0; d2=0; rate_ok=0
            if(!migration)baseline_lost++
        } else { d1=b1+0; d2=b2+0; new_seen++ }
    }
    valid_id=dec(id)
    split_credit(valid_id)
    if(valid_id && cmp(id,max_id)>0)max_id=id
    if(d1+d2>0) {
        elapsed=(key in when)&&when[key]>0?mono-when[key]:sample_dt
        rate_ok=rate_ok&&elapsed>0&&elapsed<=60000
        # DNAT only affects attribution. Keep the original lifetime key
        # for state and avoid resolving endpoints for idle connections.
        asrc=src; adst=dst; attribution=key
        from_lan=lan(src)
        to_lan=from_lan && !(src in self) ? 0 : lan(dst)
        if(!from_lan && !to_lan) {
            if(!(rs in self) && lan(rs)) {
                adst=rs; to_lan=1
                attribution=$1 "|" proto "|" src "|" sport "|" rs "|" rsp suffix
            } else if(!(rd in self) && lan(rd)) {
                asrc=rd; from_lan=1
                attribution=$1 "|" proto "|" rd "|" rdp "|" dst "|" dport suffix
            }
        }
        soft1+=sw1; soft2+=sw2; hard1+=hw1; hard2+=hw2
        other1+=d1-sw1-hw1; other2+=d2-sw2-hw2
        # Advance the original lifetime even when attribution is impossible.
        # Unknown directions are original/reply, never inferred WAN up/down.
        activity[key]=at
        observed_bytes+=d1+d2
        client=(from_lan && !(asrc in self)) || (to_lan && !(adst in self))
        if(conflict(src) || conflict(dst) || conflict(rs) || conflict(rd) ||
           (!client && !(src in self))) {
            unknown_orig+=d1; unknown_reply+=d2
        } else {
            if(client) client_bytes+=d1+d2
            else router_bytes+=d1+d2
            changes[attribution]+=d1; replies[attribution]+=d2
            if(sw1+sw2+hw1+hw2>0) {
                su[attribution]+=sw1; sd[attribution]+=sw2
                hu[attribution]+=hw1; hd[attribution]+=hw2
            }
        }
    }
    # Preserve a terminal value for the rest of this scan if it appears twice.
    prev1[key]=b1; prev2[key]=b2; pp1[key]=p1; pp2[key]=p2; when[key]=mono; oldmode[key]=mode
    observed[key]=1
    if(seq) {
        ended[key]=1; closed_seen++
        if(key in live) {
            delete live[key]; live_count--
            if(was_active[key])active_count--
            if(was_packet_lifetime[key])packet_lifetime--
        }
        if(descending && received==expected)exit
        next
    }
    live[key]=1; live_count++
    active=rate_ok&&d1+d2>0; if(active)active_count++
    was_active[key]=active; was_packet_lifetime[key]=npt==2

}
END {
    if((recent!="" && !descending) || (ring && received!=expected))bad=1
    if(bad) {
        print "{\"available\":false,\"coverage\":\"incomplete_snapshot\",\"sampled_at\":" number(at) "}" > status
        exit 2
    }
    print "@schema\t2" > newst
    print "@sample\t" number(mono) > newst
    if(ring||have_cursor)save_closed()
    print "@gaps\t" number(ring?current_gaps:old_gaps) > newst
    if(tagged)print "@sources\t" max_id > newst
    # Keep recently missing IDs until their final record arrives. A kernel
    # without the bounded final-record API reports its coverage explicitly.
    # Live baselines take priority. Retained missing IDs share the same bound;
    # a burst of entirely new flows cannot double the next state file forever.
    for(k in live)save(k)
    for(k in prev1)if(!(k in ended)&&!(k in live)) {
        if(saved<65536&&when[k]>0&&mono-when[k]<60000)
            save(k)
        else {
            forgotten=keyid(k)
            if(uint(forgotten)&&cmp(forgotten,floor_id)>0)floor_id=forgotten
        }
    }
    clean=!invalid && !lost && !gap_events && !baseline_lost && !resets && !migration
    print "@clean\t" (clean?1:0) > newst
    rate="null"
    if(clean && prior_clean && contiguous && sample_dt>0 && sample_dt<=(2*poll_interval+5)*1000) {
        rate=sprintf("%.3f",new_seen*1000/sample_dt)
        if(!report_rows)print rate
    }
    print "@floor\t" floor_id > newst
    # Match the legacy flow.state line count including metadata, not just live IDs.
    if(report_rows)printf "%d:%s\n",saved+5+((ring||have_cursor)?1:0)+(tagged?1:0),(rate=="null"?"":rate)
    for(k in changes)if(changes[k]+replies[k]>0) {
        printf "%s\t%.0f\t%.0f\n",k,changes[k],replies[k] > delta
        # Lockstep companion only for tagged scans. Keep flow.delta ABI at three fields.
        if(sources!="" && tagged)
            printf "%.0f\t%s\t%.0f\t%.0f\t%.0f\t%.0f\t%.0f\t%.0f\n",mono,k,changes[k],replies[k],su[k],sd[k],hu[k],hd[k] > sources
    }
    coverage=ring?(lost>0?"overflow":(gap_events>0?"gap":"complete")):"unavailable"
    printf "{\"attribution\":{\"observed_bytes\":%.0f,\"client_bytes\":%.0f,\"router_bytes\":%.0f,\"unknown_bytes\":%.0f,\"unknown_orig\":%.0f,\"unknown_reply\":%.0f,\"coverage\":\"%s\"},",observed_bytes,client_bytes,router_bytes,unknown_orig+unknown_reply,unknown_orig,unknown_reply,(unknown_orig+unknown_reply?"partial":"classified") > status
    source_status()
    printf "\"available\":true,\"sampled_at\":%.0f,\"sample_mono_ms\":%.0f,\"interval_ms\":%.0f,\"source\":\"conntrack\",\"lan6_missing\":%s,\"counter_coverage\":\"%s\",\"closed_coverage\":\"%s\",\"closed_gap_events\":%.0f,\"closed_lost\":%.0f,\"closed_merged\":%.0f,\"invalid_rows\":%.0f,\"counter_resets\":%.0f,\"unknown_baselines\":%.0f,\"active_connections\":%.0f,\"transferring_connections\":%.0f,\"packet_lifetime_rows\":%.0f,\"new_connections_per_second\":%s}\n",at,mono,(sample_dt>0?sample_dt:0),(missing6?"true":"false"),(resettable?(lifetime?"mixed":"resettable"):(lifetime?"lifetime":"empty")),coverage,gap_events,lost,closed_seen,invalid,resets,baseline_lost,live_count,active_count,packet_lifetime,rate > status
}
