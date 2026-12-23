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
let calls=[];
const rpc={declare:({method})=>async (action,value)=>{
   if(method=='gateway_info')return {available:true,enabled:false,revision:'r',vpn:true,vpn_state:{paired:false},hardware:{ppe:true,mcu:true}};
   calls.push([action,value]);
   if(action==='server')return {public:'a'.repeat(43)+'=',address:'10.222.254.2/32',endpoint:'192.168.1.6',port:51821,dns:'223.5.5.5'};
   if(action==='on')return {remaining:100,token:'one'};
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
    trigger = pg.locator(".uf-help-trigger")
    assert not errors, errors
    assert not switch.is_checked()
    assert hint.count() == 1 and hint.is_hidden() and hint.locator("p").count() == 2
    assert "PPE" in hint.text_content() and "192.168.1." in hint.text_content()
    snap("idle")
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
    button("Optional PassWall return").click()
    assert pg.evaluate("document.documentElement.scrollWidth<=innerWidth")
    assert pg.locator("input[readonly]").count() == 1
    button("Pair and start").click()
    assert pg.evaluate("calls.length") == 1
    pg.locator(".uf-gateway").get_by_text(messages["Cancel"], exact=True).click()
    switch.click()
    button("Switch to Default").click()
    button("Keep changes").click()
    assert pg.evaluate("calls.slice(-2)") == [["on", "r"], ["confirm", "one"]]
    assert not errors, errors
    print(
        "PASS",
        mode,
        width,
        "hidden help, transparent blur, pointer/keyboard or tap, cancel, pairing, confirmation",
    )
    pg.close()


settings_stubs = stubs.replace(", unknown='-'", "").replace(
    "calls.push([action,value]);",
    """
   if (method=='direct_info')return {aps:['ng','na','6e'].map((band,i)=>({band,ssid:'ImmortalWrt-'+['2.4G','5G','6G'][i],ifname:['ra0','rai0','rax0'][i],bridge:'br-lan'}))};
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
