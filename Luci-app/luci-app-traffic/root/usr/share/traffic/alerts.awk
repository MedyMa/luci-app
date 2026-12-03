# One bounded sample per collector round. State is private to this collector.
function uint(s) { return s ~ /^[0-9]+$/ && s+0 <= 9007199254740991 }
function limit(value, fallback) {
    return value ~ /^[0-9]+$/ && value+0 <= 1000000000 ? value+0 : fallback
}
function read_port(    line, n, fields) {
    if (dev !~ /^[a-zA-Z0-9_.-]+$/ || length(dev)>15) return
    if ((getline idx < ifindex)<=0 || !uint(idx) || idx+0<1) return
    close(ifindex)
    while ((getline line < netdev)>0) {
        sub(/^[ \t]+/, "", line)
        n=split(line,fields,/[ \t]+/)
        if (fields[1] != dev ":" || n<17) continue
        if (uint(fields[3]) && uint(fields[5]) && uint(fields[11]) && uint(fields[13])) {
            rx=fields[3]; tx=fields[11]; rd=fields[5]; td=fields[13]; port_ok=1
        }
        break
    }
    close(netdev)
}
function rule(key, value, threshold, scope,    active, duration, samples, wanted, known, unit) {
    active=0; duration=0; samples=0
    if (scope==old_scope[key] && threshold==old_limit[key] && threshold>0) {
        active=old_active[key]
        if (continuity) { duration=old_duration[key]; samples=old_samples[key] }
    }
    if (value<0 || threshold==0 || !continuity) { duration=0; samples=0 }
    else {
        wanted=active ? value<threshold*0.8 : value>=threshold
        if (wanted) { duration+=dt; samples++ }
        else { duration=0; samples=0 }
        if (duration>=hold*1000 && samples>=2) {
            active=!active; duration=0; samples=0
            unit=key=="cps" ? "new flows/s" : (key=="drops" ? "drops/s" : "packets/s")
            printf "traffic alert %s %s (%s): %.1f %s, threshold %.0f\n", key, (active?"active":"cleared"), scope, value, unit, threshold > events
        }
    }
    print key,scope,threshold,active+0,duration,samples > next_state
    known=threshold==0 || (value>=0 && continuity)
    if (key!="pps") printf ","
    printf "\"%s\":{\"rate\":%s,\"active\":%s}",key,(value<0?"null":sprintf("%.3f",value)),(!known?"null":(active?"true":"false"))
}
BEGIN {
    OFS="\t"
    hold=limit(hold,30); if (hold<1) hold=30
    pps_limit=limit(pps_limit,100000); cps_limit=limit(cps_limit,1000); drop_limit=limit(drop_limit,10)
    while ((getline line < state)>0) {
        split(line,f,"\t")
        if (f[1]=="clock") { prior=f[2]+0; old_hold=f[3]+0 }
        else if (f[1]=="port") { previous_port=f[2]; p_rx=f[3]; p_tx=f[4]; p_rd=f[5]; p_td=f[6] }
        else if (f[1] ~ /^(pps|cps|drops)$/) {
            old_scope[f[1]]=f[2]; old_limit[f[1]]=f[3]+0; old_active[f[1]]=f[4]=="1"
            old_duration[f[1]]=f[5]+0; old_samples[f[1]]=f[6]+0
        }
    }
    close(state)
    if ((getline line < uptime)>0) {
        split(line,f," ")
        if (f[1] ~ /^[0-9]+([.][0-9]+)?$/) now=int(f[1]*1000+0.5)
    }
    close(uptime)
    dt=now-prior
    continuity=prior>0 && now>prior && dt<=(2*interval+5)*1000 && hold==old_hold
    print "clock",sprintf("%.0f",now),hold > next_state
    read_port()
    pps=-1; drops=-1
    port=port_ok ? dev "#" idx : (old_scope["pps"]!="" ? old_scope["pps"] : "-")
    if (port_ok) {
        if (continuity && port==previous_port && rx+0>=p_rx+0 && tx+0>=p_tx+0 && rd+0>=p_rd+0 && td+0>=p_td+0) {
            pps=((rx-p_rx)+(tx-p_tx))*1000/dt
            drops=((rd-p_rd)+(td-p_td))*1000/dt
        }
        print "port",port,rx,tx,rd,td > next_state
    }
    # A missing rate is distinct from an observed quiet interval.
    cps=new_cps ~ /^[0-9]+([.][0-9]+)?$/ ? new_cps+0 : -1
    printf "{\"device\":%s,", (port_ok?"\"" dev "\"":"null")
    rule("pps",pps,pps_limit,port)
    rule("cps",cps,cps_limit,"R4")
    rule("drops",drops,drop_limit,port)
    print "}"
}
