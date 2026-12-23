"""Click through the real LuCI control in an offline Chromium DOM with stubbed ubus."""

import json
import os
import re
from pathlib import Path

from playwright.sync_api import sync_playwright

base = Path(__file__).resolve().parents[1] / "htdocs/luci-static/resources/view/unifi"
assets = Path(os.getenv("UNIFI_ASSETS", base))
source = (assets / "overview.js").read_text()


def parts(start, end):
    return source[source.index(start) : source.index(end, source.index(start))]


stubs = """
const _=s=>messages[s] || s, unknown='-';
String.prototype.format=function(x){return this.replace(/%[ds]/,x)};
const E=(tag,attrs={},children=[])=>{
   const e=document.createElement(tag);
   for(const [k,v] of Object.entries(attrs))
       if(typeof v=='function')e.addEventListener(k,v);
       else e.setAttribute(k,v);
   e.append(...(Array.isArray(children)?children:[children]));
   return e;
};
let calls=[], reads=0, hold, state={available:true,enabled:false,revision:'r',vpn:true,vpn_state:{paired:false},hardware:{ppe:true,mcu:true}};
let pauseRead=false, proof=false, sample={index:7,v4_proxy:5,v4_response:6,v6_proxy:0,v6_response:0};
const rpc={declare:({method})=>async (action,value)=>{
   if(method=='gateway_info'){
     reads++;
     if(pauseRead)return new Promise(resolve=>{hold=resolve});
     return state;
   }
   if (action==='pair-dual') state.vpn_state={paired:true,active:true,connected:true,ipv6:true};
   calls.push([action,value]);
   if(action==='server')return {public:'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopq=',address6:'fd42:be14:222::2/128',dns6:'2400:3200::1',address:'10.222.254.2/32',endpoint:'192.168.1.6',port:51821,dns:'223.5.5.5'};
   if(action==='probe')return state.vpn_state.connected?{connected:true,sample:{...sample}}:{error:'return_unavailable'};
   if(action==='on-protected'&&!state.vpn_state.connected)return {error:'return_unavailable'};
   if(action==='on'||action==='on-protected')return {remaining:100,token:'one'};
   if(action==='confirm'&&!proof)return {error:'return_unverified'};
   return {saved:true};
}};

const modal=document.body.appendChild(E('div',{id:'modal_overlay',tabindex:-1},
    [E('div',{class:'modal',role:'dialog','aria-modal':'true'})]));
const ui={showModal(title,items,...classes){
    const dlg=modal.firstElementChild;
    dlg.setAttribute('class','modal');
    dlg.classList.add(...classes);
    dlg.replaceChildren(E('h4',{},title),...items);
    document.body.classList.add('modal-overlay-active');
    modal.focus();
    return dlg;
},hideModal(){document.body.classList.remove('modal-overlay-active');modal.blur();}};
modal.addEventListener('keydown',ev=>{
    if(ev.key==='Escape') modal.querySelector('.right > button')?.click();
});
function reload() {}
reload.canEdit=()=>true;
reload.capture=()=>reload.canEdit;
"""
# Optional real Argon cascade and screenshots, with no device or network access.
theme = os.getenv("ARGON_CSS")
output = os.getenv("SCREENSHOTS")
messages = {"Cancel": "取消", "Save and apply": "保存并应用"}
po = (base.parents[4] / "po/zh_Hans/unifi.po").read_text()
messages.update(re.findall(r'^msgid "([^"\n]*)"\nmsgstr "([^"\n]+)"', po, re.MULTILINE))
script = (
    f"const messages={json.dumps(messages)};"
    + stubs
    + parts("const gatewayInfo", "const getDirect")
    + parts("function t(value)", "function metric")
    + parts("const iconSymbols", "const appleIdentifierKinds")
    + parts("function settingsTitle", "function settingsField")
    + parts("function showSaveDialog", "function editModel")
    + parts("function settingsCategories", "function localWifiSettings")
    + """
function showDirectWifi(back,reload){window.trialOpened=true;back()}
const err=div('uf-error',[]);
const categories=settingsCategories([
    {key:'basic',label:_('Basic settings'),sections:[E('input',{id:'draft'})]},
    {key:'wifi',label:_('Wi-Fi provisioning'),sections:[]},
    gatewaySettings(reload,()=>reopen()),
    {key:'advanced',label:_('Advanced options'),sections:[]}
],err);
const reopen=showSaveDialog(settingsTitle(_('UniFi settings'),'ImmortalWrt · E7'),true,
    categories.form,err,async()=>false,reload,{layout:'uf-category-dialog'});
document.querySelector('#draft').value='draft';
categories.select('gateway');
"""
)


def test_page(browser, width, mode):
    mobile = width < 500
    pg = browser.new_page(
        viewport={"width": width, "height": 720},
        has_touch=mobile,
        color_scheme="dark" if mode == "light" else "light",
    )
    errors = []
    pg.on("pageerror", lambda er: errors.append(str(er)))
    pg.set_default_timeout(3000)
    pg.set_content(f'<html lang="zh-CN" data-argon-mode="{mode}"><body></body></html>')
    if theme:
        for filename in ("base.css", "admin.css"):
            pg.add_style_tag(path=Path(theme) / filename)
    pg.add_style_tag(path=assets / "style.css")
    pg.add_script_tag(content=script)

    def snap(name):
        if output:
            pg.locator(".modal").screenshot(
                path=Path(output) / f"{name}-{mode}-{width}.png"
            )

    def button(s):
        return pg.get_by_role("button", name=messages.get(s, s), exact=True)

    switch = pg.get_by_role("switch")
    hint = pg.locator("#uf-gw-native-help")
    trigger = pg.locator("[aria-controls=uf-gw-native-help]")
    assert not errors, errors
    assert not switch.is_checked()
    assert hint.count() == 1 and hint.is_hidden() and hint.locator("p").count() == 2
    assert "PPE" in hint.text_content() and "192.168.1." in hint.text_content()
    snap("idle")
    for slug in ("return", "pair", "guide", "verify"):
        info = pg.locator(f"[aria-controls=uf-gw-{slug}-help]")
        tip = pg.locator(f"#uf-gw-{slug}-help")
        assert tip.is_hidden()
        height = pg.locator(".uf-settings-content").evaluate("e=>e.scrollHeight")
        if mobile:
            info.tap()
        else:
            info.hover()
        tip.wait_for(state="visible")
        assert tip.evaluate("""e=>{
            const r=e.getBoundingClientRect(), b=e.closest('.uf-settings-content').getBoundingClientRect();
            const style=getComputedStyle(e);
            return style.position==='absolute'&&style.backgroundColor==='rgba(0, 0, 0, 0)'&&style.backdropFilter.includes('blur(')
                && r.left>=b.left-1&&r.right<=b.right+1&&r.top>=b.top-1&&r.bottom<=b.bottom+1;
        }""")
        assert height == pg.locator(".uf-settings-content").evaluate("e=>e.scrollHeight")
        if slug=="return":
            snap("return")
        if mobile:
            info.tap()
        else:
            pg.mouse.move(1,1)
        tip.wait_for(state="hidden")
        assert pg.evaluate("calls.length")==0
    assert pg.locator(".uf-gw-steps").is_visible()
    if mobile:
        trigger.tap()
    else:
        trigger.hover()
    hint.wait_for(state="visible")
    assert hint.evaluate("""e=>{const s=getComputedStyle(e);
        return s.backgroundColor==='rgba(0, 0, 0, 0)' && s.backgroundImage==='none'
            && s.backdropFilter.includes('blur(') && e.scrollWidth<=e.clientWidth+1}""")
    assert hint.evaluate("""e=>{const r=e.getBoundingClientRect(),b=e.closest('.uf-settings-content').getBoundingClientRect();
        return r.left>=b.left && r.right<=b.right+1 && r.top>=b.top && r.bottom<=b.bottom+1}""")
    snap("hover")
    if mobile:
        trigger.tap()
    else:
        pg.mouse.move(1, 1)
        hint.wait_for(state="hidden")
        switch.focus()
        pg.keyboard.press("Tab")
        hint.wait_for(state="visible")
        pg.keyboard.press("Escape")
    hint.wait_for(state="hidden")
    assert pg.evaluate("calls.length") == 0
    switch.click()
    snap("switch")
    choices = pg.locator(".uf-gw-choices button")
    if width <= 480:
        assert choices.count() == 3
        assert len({b.bounding_box()["y"] for b in choices.all()}) == 1
        for idx in (1, 2, 0):
            choices.nth(idx).tap()
            assert choices.nth(idx).get_attribute("aria-pressed") == "true"
            assert pg.locator(".uf-gw-advice p:visible").count() == 1
            assert pg.locator(f"#uf-advice-{idx}").is_visible()
            assert pg.locator(".uf-gw-deadline").is_visible() == (idx != 2)
            assert pg.evaluate("calls.length") == 0
            if idx == 1:
                snap("policy")
    else:
        assert choices.first.is_hidden()
        assert pg.locator(".uf-gw-advice p:visible").count() == 3
    assert pg.locator(".uf-gw-dialog .uf-gw-route").count() == 1
    assert pg.locator(".uf-gw-advice p").count() == 3
    assert "100" in pg.locator(".uf-gw-advice strong").text_content()
    assert pg.locator(".uf-gw-advice").evaluate("e=>e.scrollWidth<=e.clientWidth+1")
    assert pg.evaluate("calls.length") == 0
    pg.keyboard.press("Escape")
    assert not switch.is_checked() and pg.locator("#draft").input_value() == "draft"
    pair_step = pg.locator(".uf-gw-step").first
    guide_step = pg.locator(".uf-gw-step").nth(1)
    verify_step = pg.locator(".uf-gw-step").nth(2)
    assert pg.evaluate("reads") == 1
    pg.locator("#uf-category-basic").click()
    pg.locator("#uf-category-gateway").click()
    assert pg.evaluate("reads") == 1
    guide_step.click()
    assert pg.locator(".uf-gw-instruction").count() == 6
    snap("guide")
    button("Back").click()
    assert pg.evaluate("calls.length") == 0
    switch.click()
    protect = pg.locator(".uf-gw-protect input")
    assert protect.is_checked()
    protect.click()
    assert "跳过" in pg.locator(".uf-gw-protect").text_content()
    protect.click()
    button("Switch to Default").click()
    assert pg.evaluate("calls.pop()") == ["on-protected", "r"]
    assert "WireGuard" in pg.locator(".uf-gw-message [role=status]").text_content()
    pg.keyboard.press("Escape")
    assert not switch.is_checked()
    verify_step.click()
    button("Set up a test Wi-Fi").click()
    assert pg.evaluate("window.trialOpened") and pg.evaluate("calls.pop()") == ["probe", ""]
    pair_step.click()
    assert pg.evaluate("document.documentElement.scrollWidth<=innerWidth")
    assert pg.locator("input[readonly]").count() == 1
    dual = pg.locator(".uf-gw-dual input")
    assert not dual.is_checked()
    dual.click()
    assert pg.locator(".uf-gw-v6").is_visible()
    assert "fd42:be14:222::2/128" in pg.locator(".uf-gw-v6").text_content()
    snap("pair")
    peer = pg.locator(".uf-gw-pair input[type=text]:not([readonly])")
    peer.fill("draft")
    pg.locator("#uf-category-basic").click()
    pg.locator("#uf-category-gateway").click()
    button("UCG policy guide").click()
    pg.keyboard.press("Escape")
    assert peer.input_value() == "draft" and dual.is_checked()
    button("Pair and start").click()
    assert pg.evaluate("calls.length") == 1
    pg.locator(".uf-gateway").get_by_text(messages["Cancel"], exact=True).click()
    assert pg.evaluate("reads") == 2
    pg.evaluate("pauseRead=true")
    pg.locator(".uf-gw-refresh").click()
    assert switch.is_disabled() and pg.locator(".uf-gw-steps").is_visible()
    pg.locator("#uf-category-basic").click()
    pg.locator("#uf-category-gateway").click()
    assert pg.evaluate("reads") == 3
    pg.evaluate("hold(null)")
    assert pg.locator(".uf-gateway > .uf-error").is_visible() and switch.is_disabled()
    pg.evaluate("pauseRead=false")
    pg.locator(".uf-gw-refresh").click()
    assert switch.is_enabled()
    pair_step.click()
    dual.click()
    sample = "b" * 43 + "="
    peer.fill(sample)
    button("Pair and start").click()
    assert pg.evaluate("calls.at(-1)") == ["pair-dual", sample]
    assert messages["Dual stack"] in pg.locator(".uf-gw-status").text_content()
    assert pg.locator(".uf-gw-step").last.is_visible()
    snap("paired")
    pg.evaluate("state.vpn_state={paired:true,incomplete:true,active:false,connected:false}")
    pg.locator(".uf-gw-refresh").click()
    assert messages["Incomplete pairing"] in pg.locator(".uf-gw-status").text_content()
    assert not pg.locator(".uf-gw-connected").count()
    assert pair_step.is_enabled()
    pg.evaluate("state.vpn_state={paired:true,active:true,connected:true,ipv6:true}")
    pg.locator(".uf-gw-refresh").click()
    assert messages["Recent WireGuard handshake"] in pg.locator(".uf-gw-status").text_content()
    verify_step.click()
    assert pg.locator(".uf-gw-sample").count() == 2
    assert not pg.locator(".uf-gw-ok").count()
    pg.evaluate("sample.v4_proxy++;sample.v4_response++;sample.v6_proxy++")
    button("Check again").click()
    assert pg.locator(".uf-gw-ok").count() == 1
    assert pg.locator(".uf-gw-message").evaluate("e=>e.scrollWidth<=e.clientWidth+1")
    snap("verify")
    pg.evaluate("sample.index++")
    button("Check again").click()
    assert not pg.locator(".uf-gw-ok").count()
    button("Back").click()
    switch.click()
    button("Switch to Default").click()
    assert button("Keep changes").is_disabled()
    pg.locator(".uf-gw-message .uf-check input").click()
    button("Keep changes").click()
    assert "UCG" in pg.locator(".uf-gw-message [role=alert]").text_content()
    assert pg.evaluate("calls.slice(-2)") == [["on-protected", "r"], ["confirm", "one"]]
    assert button("Revert now").is_enabled()
    pg.evaluate("proof=true")
    button("Keep changes").click()
    assert not pg.evaluate("document.body.classList.contains('modal-overlay-active')")
    assert not errors, errors
    print(
        "PASS",
        mode,
        width,
        "transparent tooltips, pairing, policy, return probe, protected switch and rollback controls",
    )
    pg.close()


settings_stubs = stubs.replace(", unknown='-'", "").replace(
    "calls.push([action,value]);",
    """
   if (method=='direct_info')return {profiles:[],bands:{na:true},bridge:'br-wan',network:'wan',gateway:'192.168.1.1',aps:['ng','na','6e'].map((band,i)=>({band,ssid:'ImmortalWrt-'+['2.4G','5G','6G'][i],ifname:['ra0','rai0','rax0'][i],bridge:'br-lan'}))};
   calls.push([method,action,value]);
""",
)
settings_setup = """
const d={settings:{enabled:true,wired_host:true,npu_assist:false,auto_provision:false,wlan_id:'',sections:[],inform_url:'http://192.168.1.1:8080/inform',firmware_version:'',management_network:'wan',provision_network:''},running:true,paired:true,model:'E7',networks:['wan','lan'],default_version:'8.8.16.20189',hostname:'ImmortalWrt',candidates:[],slots:[],radios:[],clients:[],controller_wlans:[]};
window.show=enabled=>{
  d.settings.npu_assist=enabled;
  const top=topology(d,false,reload), band=distribution(d);
  if (!top.querySelector('.uf-host') || /NPU/.test(top.textContent+band.textContent))throw Error('unexpected dashboard change');
  showSettings(d,reload);
};
window.show(false);
"""
settings_script = (
    f"const messages={json.dumps(messages)};const L={{env:{{apply_display:0}},hasViewPermission:()=>true}},N_=(_,s)=>s;"
    + settings_stubs
    + source[: source.rindex("return view.extend(")]
    + settings_setup
)


def test_assist(br, width, mode):
    touch = width < 500
    pg = br.new_page(
        viewport={"width": width, "height": 730}, has_touch=touch, color_scheme=mode
    )
    pg.set_default_timeout(2400)
    errors = []
    pg.on("pageerror", lambda error: errors.append(str(error)))
    pg.set_content(f'<html lang="zh-CN" data-argon-mode="{mode}"><body></body></html>')
    if theme:
        for name in ("base", "admin"):
            pg.add_style_tag(path=Path(theme) / (name + ".css"))
    pg.add_style_tag(path=assets / "style.css")
    pg.add_script_tag(content=settings_script)
    assert not errors, errors
    pg.locator("#uf-category-gateway").click()
    pg.locator(".uf-gw-step").nth(2).click()
    pg.locator(".uf-gw-trial button").click()
    assert pg.locator(".uf-direct-form input[type=text]").input_value() == "BPI-R4-UCG"
    assert pg.locator(".uf-direct-form input:checked").count() == 1
    pg.keyboard.press("Escape")
    assert pg.locator("#uf-settings-gateway").is_visible()
    assert pg.evaluate("calls.pop()") == ["gateway_change", "probe", ""]
    for before in [False, True]:
        if before:
            pg.evaluate("show(true)")
        pg.locator("#uf-category-advanced").click()
        s = pg.locator("#uf-npu-assist")
        assert s.is_visible() and s.is_checked() == before
        assert pg.locator("#uf-settings-advanced [role=switch]").count() == 1
        assert pg.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert pg.locator(".uf-settings-content").evaluate(
            "e=>e.scrollWidth<=e.clientWidth+1"
        )

        def snap(label):
            if output:
                pg.locator(".modal").screenshot(
                    path=Path(output) / f"{label}-{mode}-{width}.png"
                )

        if not before:
            snap("advanced")
            hint = pg.locator("#uf-npu-assist-help")
            trig = pg.locator("[aria-controls=uf-npu-assist-help]")
            assert hint.is_hidden()
            if touch:
                trig.tap()
            else:
                trig.hover()
            hint.wait_for(state="visible")
            assert hint.evaluate("""e=>{const s=getComputedStyle(e),r=e.getBoundingClientRect(),c=e.closest('.uf-settings-content').getBoundingClientRect();
                return s.backgroundColor==='rgba(0, 0, 0, 0)' && s.backgroundImage==='none' && s.backdropFilter.includes('blur(') &&
                  r.left>=c.left-1 && r.right<=c.right+1 && r.top>=c.top-1 && r.bottom<=c.bottom+1}""")
            snap("advanced-info")
            if touch:
                trig.tap()
            else:
                pg.mouse.move(1, 1)
            hint.wait_for(state="hidden")
        s.click()
        assert s.is_checked() != before
        pg.get_by_role("button", name=messages["Save and apply"], exact=True).click()
        pg.wait_for_function(
            "!document.body.classList.contains('modal-overlay-active')"
        )
        method, old, new = pg.evaluate("calls.pop()")
        assert method == "configure"
        old, new = json.loads(old), json.loads(new)
        assert new == dict(old, npu_assist=not before), (old, new)
        assert pg.evaluate("calls.length") == 0
    assert not errors, errors
    print(
        "PASS Argon",
        mode,
        width,
        "advanced switch in both directions, unchanged dashboard, transparent help, only assist flag changed",
    )
    pg.close()


with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path="/usr/bin/chromium", headless=True)
    for width in (1024, 360):
        for mode in ("dark", "light"):
            test_page(browser, width, mode)
            test_assist(browser, width, mode)
    browser.close()
