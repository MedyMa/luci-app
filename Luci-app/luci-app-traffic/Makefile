include $(TOPDIR)/rules.mk

PKG_NAME:=luci-app-traffic
PKG_VERSION:=2.0.1
PKG_RELEASE:=16
PKG_LICENSE:=Apache-2.0
LUCI_PKGARCH:=all

LUCI_TITLE:=LuCI per-application traffic statistics
LUCI_DESCRIPTION:=Per-application traffic statistics, UCG style: the totals come from the WAN interface counters, so they stay right with flow offloading on; the per-application breakdown comes from conntrack with optional per-flow and per-client name hints, and the proxy tunnel is accounted separately.
LUCI_DEPENDS:=+luci-base +lua +luci-lib-nixio +luci-lib-jsonc +curl +ca-bundle +coreutils-timeout +python3-light +python3-ctypes

define Build/Prepare/$(PKG_NAME)
	$(call Build/Prepare/Default)
	# LuCI preserves source modes. Serve public assets even after a private checkout.
	find $(PKG_BUILD_DIR)/htdocs $(PKG_BUILD_DIR)/root/www -type d -exec chmod 0755 {} +
	find $(PKG_BUILD_DIR)/htdocs $(PKG_BUILD_DIR)/root/www -type f -exec chmod 0644 {} +
	chmod 0755 $(PKG_BUILD_DIR)/root/etc/uci-defaults/40_luci-traffic
	chmod 0755 $(PKG_BUILD_DIR)/root/etc/init.d/traffic $(PKG_BUILD_DIR)/root/etc/init.d/traffic-boot
	chmod 0755 $(PKG_BUILD_DIR)/root/usr/libexec/rpcd/luci.traffic
	chmod 0755 $(PKG_BUILD_DIR)/root/usr/share/traffic/collector.sh
	chmod 0755 $(PKG_BUILD_DIR)/root/usr/share/traffic/fetch-icons.sh
	chmod 0755 $(PKG_BUILD_DIR)/root/usr/share/traffic/website-icons.sh
	chmod 0755 $(PKG_BUILD_DIR)/root/usr/share/traffic/live.sh
	chmod 0755 $(PKG_BUILD_DIR)/root/usr/share/traffic/realtime.sh
	$(SED) 's|^COLLECTOR_VERSION=.*|COLLECTOR_VERSION=$(PKG_VERSION)-r$(PKG_RELEASE)|' \
		$(PKG_BUILD_DIR)/root/usr/share/traffic/collector.sh
	$(INSTALL_DIR) $(PKG_BUILD_DIR)/root/usr/lib/lua/luci/i18n
	po2lmo ${CURDIR}/translations/zh_Hans/traffic.po \
		$(PKG_BUILD_DIR)/root/usr/lib/lua/luci/i18n/traffic.zh-cn.lmo
endef

define Package/$(PKG_NAME)/conffiles
/etc/config/traffic
endef

define Package/$(PKG_NAME)/prerm
#!/bin/sh
[ -n "$$IPKG_INSTROOT" ] && exit 0
[ "$${1:-}" != "upgrade" ] && [ "$${PKG_UPGRADE:-0}" != "1" ] || exit 0
# Keep upgrades independent of de-installation. Explicit removal must
# also work when invoked without OpenWrt's default service wrapper.
if [ -x /etc/init.d/traffic ]; then
    /etc/init.d/traffic stop >/dev/null 2>&1 || exit 1
    /etc/init.d/traffic disable >/dev/null 2>&1 || exit 1
    [ ! -x /etc/init.d/traffic-boot ] || /etc/init.d/traffic-boot disable >/dev/null 2>&1 || exit 1
fi
# An incomplete legacy install can have a ledger but no retire helper.
# Never remove such a ledger or move any CX0 guard away from its path.
# Retain the unguarded directory on tmpfs for manual recovery.
if [ ! -e /usr/share/traffic/identity.py ] && [ ! -L /usr/share/traffic/identity.py ] &&
   [ -d /tmp/traffic ] && [ ! -L /tmp/traffic ]; then
    clean=1
    for mark in /tmp/traffic-cx0 /tmp/traffic/cx0.* /etc/traffic/cx0.fault /etc/config/.traffic-cx0.fault; do
        if [ -e "$$mark" ] || [ -L "$$mark" ]; then clean=0; fi
    done
    if [ "$$clean" = 1 ]; then
        retained=$$(mktemp -d /tmp/traffic-retained.XXXXXX) || exit 1
        mv /tmp/traffic "$$retained/state" || exit 1
        echo "traffic: retained incomplete installation in $$retained" >&2
        exit 0
    fi
fi
if /usr/bin/python3 -B /usr/share/traffic/identity.py --retire; then
    exit 0
fi
# A failed pre-deinstall does not veto APK removal of keep.d. On an
# uncertain shutdown leave a non-package-owned, configuration-only veto.
veto=/etc/config/.traffic-cx0.fault
if [ ! -e "$$veto" ] && [ ! -L "$$veto" ]; then
    (umask 077; set -C; printf '%s\n' 'cx0 blocked v1' >"$$veto") && sync
fi
if [ ! -s "$$veto" ] || [ -L "$$veto" ]; then
    echo "traffic: veto not durable, do not proceed with upgrade or reinstall" >&2
fi
exit 1
endef

define Package/$(PKG_NAME)/postinst
#!/bin/sh
if [ -z "$$IPKG_INSTROOT" ]; then
	[ -f /etc/uci-defaults/40_luci-traffic ] && chmod 0755 /etc/uci-defaults/40_luci-traffic
	[ -f /etc/init.d/traffic ] && chmod 0755 /etc/init.d/traffic
	[ ! -x /etc/init.d/traffic-boot ] || /etc/init.d/traffic-boot enable >/dev/null 2>&1 || exit 1
	[ -f /usr/libexec/rpcd/luci.traffic ] && chmod 0755 /usr/libexec/rpcd/luci.traffic
	[ -f /usr/share/traffic/collector.sh ] && chmod 0755 /usr/share/traffic/collector.sh
	rm -rf /tmp/luci-modulecache/ /var/luci-modulecache/
	rm -f /tmp/luci-indexcache /tmp/luci-indexcache.* /var/luci-indexcache.* 2>/dev/null
	[ -x /etc/init.d/rpcd ] && /etc/init.d/rpcd reload >/dev/null 2>&1 || true
	[ -x /etc/uci-defaults/40_luci-traffic ] && /etc/uci-defaults/40_luci-traffic >/dev/null 2>&1
	if [ -x /etc/init.d/traffic ]; then
		if [ "$${PKG_UPGRADE:-0}" != "1" ]; then
			/etc/init.d/traffic enable >/dev/null 2>&1
		fi
		if /etc/init.d/traffic enabled; then
			/etc/init.d/traffic restart >/dev/null 2>&1 || exit 1
		fi
	fi
fi
exit 0
endef

include $(TOPDIR)/feeds/luci/luci.mk

# include/scan.mk finds packages by grepping their Makefile for "call
# BuildPackage", so this marker is what makes the package discoverable at all -
# without it the SDK skips the directory silently and the package is not built.
# call BuildPackage - OpenWrt buildroot signature
