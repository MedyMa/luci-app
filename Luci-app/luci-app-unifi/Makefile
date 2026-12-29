include $(TOPDIR)/rules.mk

PKG_NAME:=luci-app-unifi
PKG_VERSION:=2.0
PKG_RELEASE:=95
PKG_LICENSE:=GPL-2.0-or-later

LUCI_TITLE:=UniFi management for the MediaTek BE14 access point
LUCI_DEPENDS:=+luci-base +be14-ucg +wireless-tools +vlan-bridge +jshn
LUCI_EXTRA_DEPENDS:=be14-ucg (>=1.0-r100), vlan-bridge (>=1-r5), mtwifi-cfg (>=1-r50)
PKG_PO_VERSION:=$(PKG_VERSION)-r$(PKG_RELEASE)
LUCI_PKGARCH:=all
# Skip LuCI's CSS pass for this package because csstidy drops its @container rules.
override CONFIG_LUCI_CSSTIDY:=

# LuCI preserves checkout modes when copying these public resources.
define Build/Prepare/luci-app-unifi
	umask | grep -qxE '0?0[012][012]' || { echo 'Use umask 022 to build readable LuCI packages' >&2; exit 1; }
	chmod -R u=rwX,go=rX $(PKG_BUILD_DIR)/htdocs $(PKG_BUILD_DIR)/root
endef

include $(TOPDIR)/feeds/luci/luci.mk

# call BuildPackage - OpenWrt buildroot signature
