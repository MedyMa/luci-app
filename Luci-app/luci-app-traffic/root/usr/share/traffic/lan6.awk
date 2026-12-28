# Shared by CT, nft and the optional live fallback. Do not convert a 128-bit
# address to an awk number. Compare full hex digits and at most three bits.
function full6(a,    pair,l,r,n,nl,nr,i,v,out) {
    a=tolower(a)
    if (a !~ /^[a-f0-9:]+$/ || a ~ /:::/) return ""
    n=split(a,pair,"::")
    nl=pair[1]=="" ? 0 : split(pair[1],l,":")
    nr=n==1 || pair[2]=="" ? 0 : split(pair[2],r,":")
    if (n>2 || (n==1 && nl!=8) || (n==2 && nl+nr>=8)) return ""
    for (i=1;i<=8;i++) {
        v=i<=nl ? l[i] : (i>8-nr ? r[i-8+nr] : "0")
        if (!length(v) || length(v)>4) return ""
        out=out (i>1?":":"") substr("0000" v,length(v)+1)
    }
    return out
}
function prefix6(hex,bits,    k,rem,d) {
    k=int(bits/4); rem=bits%4
    if (!rem) return "x" substr(hex,1,k)
    d=index("0123456789abcdef",substr(hex,k+1,1))-1
    return "x" substr(hex,1,k) ":" int(d/(rem==1?8:(rem==2?4:2)))
}
function add6(spec,    f,a,bits,h,i,n,legacy,key) {
    spec=tolower(spec)
    if (spec !~ /\//) {
        # Historical manual hextet prefixes, including partial final digits.
        sub(/::$/,":",spec)
        n=split(spec,f,":")
        if (n<2 || n>8) return
        for (i=1;i<=n;i++) {
            if (length(f[i])>4 || f[i] ~ /[^a-f0-9]/ || (i<n && !length(f[i]))) return
            legacy=legacy (i<n ? substr("0000" f[i],length(f[i])+1) : f[i])
        }
        bits=4*length(legacy); h=legacy
    } else {
        if (split(spec,f,"/")!=2 || f[2]!~/^[0-9]+$/) return
        bits=f[2]+0; h=full6(f[1])
        if (!length(h) || bits<1 || bits>128) return
        gsub(/:/,"",h)
    }
    key=prefix6(h,bits)
    if (v6net[bits,key]) return
    v6net[bits,key]=1; v6bits[bits]=1
    v6list=v6list (v6list==""?"":" ") spec
}
# IPv4 is exact in awk doubles. Use decimal keys, since implicit conversion
# can round different /32 networks to the same six-digit string.
function number4(a,    oct,i,n) {
    if (split(a,oct,".")!=4) return -1
    for (i=1;i<=4;i++) {
        if (oct[i]!~/^(0|[1-9][0-9]?[0-9]?)$/ || oct[i]+0>255) return -1
        n=n*256+oct[i]
    }
    return n
}
function add4(spec,    f,h,bits,key,j) {
    if (!index(spec,"/")) {
        # Preserve explicit legacy text prefixes such as 192.168.1.
        if (spec ~ /^[0-9][0-9.]*$/) legacy4[spec]=1
        return
    }
    if (split(spec,f,"/")!=2 || f[2]!~/^[0-9]+$/) return
    h=number4(f[1]); bits=f[2]+0
    if (h<0 || bits<1 || bits>32) return
    v4size[bits]=1
    for (j=bits;j<32;j++) v4size[bits]*=2
    key=sprintf("%.0f",int(h/v4size[bits]))
    if ((bits SUBSEP key) in v4net) return
    v4net[bits,key]=1
    v4list=v4list (v4list==""?"":" ") spec
}
function conflict4(a) {
    return a!="" && !index(a,":") && (veto4=="all" || (a in denied4))
}
function lan4match(a,    n,bits) {
    # The network, veto set and manual overrides are fixed for this scan.
    # Cache only positive matches so a burst of WAN peers costs no memory.
    if (a in client4) return 1
    if (a=="" || conflict4(a)) return 0
    for (bits in legacy4) if (index(a,bits)==1) return 1
    n=number4(a)
    if (n<0) return 0
    for (bits in v4size)
        if ((bits SUBSEP sprintf("%.0f",int(n/v4size[bits]))) in v4net) {
            if (nclients4<4096) { client4[a]=1; nclients4++ }
            return 1
        }
    return 0
}
function conflict(a) {
    return index(a,":") ? conflict6(a) : conflict4(a)
}
function conflict6(a) {
    return index(a,":") && (veto6=="all" || (a in veto))
}
function lan(a,    bits) {
    if (!index(a,":")) return lan4match(a)
    if (length(a)!=39) a=full6(a)
    if (conflict6(a)) return 0
    gsub(/:/,"",a)
    if (length(a)!=32) return 0
    a=tolower(a)
    for (bits in v6bits)
        if ((bits SUBSEP prefix6(a,bits)) in v6net) return 1
    return 0
}
BEGIN {
    count4=split(veto4,items4," ")
    for (i4=1;i4<=count4;i4++) denied4[items4[i4]]=1
    count4=split(lan4,items4,/[ ,\t]+/)
    for (i4=1;i4<=count4;i4++) add4(items4[i4])
    veto_count=split(veto6,veto_items," ")
    for (veto_i=1;veto_i<=veto_count;veto_i++) veto[veto_items[veto_i]]=1
    v6count=split(lan6,v6items,/[ ,\t]+/)
    for (v6i=1;v6i<=v6count;v6i++) add6(v6items[v6i])
}
