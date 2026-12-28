-- Exercise the production DAT transformation without running netifd or touching Wi-Fi.
local f = assert(io.open(arg[1], "r"))
local text = f:read("*a")
f:close()
local body = assert(text:match("(local function apply_mlo_policy.-)local function mld_writer_signature"))
local apply = assert(loadstring(body .. "return apply_mlo_policy"))()
local dat = { BssidNum = 3, EHT_ApEmlsr_mr = "1;0", EHT_ApT2lmNegoSupport = "1" }
local removed = {}
assert(apply({}, dat, removed) and #removed == 0 and not dat.MloSavedMode)
assert(apply({eht_emlsr="0", eht_eml_timeout="10", eht_t2lm="3"}, dat, removed))
assert(dat.EHT_ApEmlsr_mr == "0;0;0" and dat.EHT_ApEmlsr_mr_trans_to == "10;10;10")
assert(dat.EHT_ApT2lmNegoSupport == "3;3;3")
assert(apply({eht_emlsr="1", eht_t2lm="1"}, dat, removed))
assert(dat.MloSavedMode == "1;0" and not dat.EHT_ApEmlsr_mr_trans_to)
assert(apply({}, dat, removed))
assert(dat.EHT_ApEmlsr_mr == "1;0" and dat.EHT_ApT2lmNegoSupport == "1")
assert(not dat.MloSavedMode and not dat.MloSavedMapping and #removed == 4)
for _, bad in ipairs({{eht_eml_timeout="11"}, {eht_eml_timeout="-1"}, {eht_emlsr="2"},
        {eht_eml_omn="1;0"}, {eht_t2lm="2"}, {eht_t2lm="03"}}) do
    assert(not apply(bad, dat, {}))
end