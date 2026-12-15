include $(TOPDIR)/rules.mk
PKG_NAME:=dpdk
PKG_VERSION:=24.11.8
PKG_RELEASE:=14
PKG_SOURCE:=dpdk-$(PKG_VERSION).tar.xz
PKG_SOURCE_URL:=https://fast.dpdk.org/rel/
PKG_HASH:=f3dbfac841b2db8e53a97d68a5e14ebc943327a955f0afb97f8c14f544fbc4aa
PKG_BUILD_DIR:=$(BUILD_DIR)/dpdk-stable-$(PKG_VERSION)
PKG_BUILD_PARALLEL:=1
PKG_LICENSE:=BSD-3-Clause
PKG_FILE_DEPENDS:=$(CURDIR)/app $(CURDIR)/flow.rules

include $(INCLUDE_DIR)/package.mk
include $(INCLUDE_DIR)/meson.mk

define Package/dpdk
  SECTION:=net
  CATEGORY:=Network
  TITLE:=MTK DPDK interface monitoring and isolated forwarding
  DEPENDS:=@aarch64 +libpthread +librt
endef

define Build/Prepare
	$(call Build/Prepare/Default)
	mkdir -p $(PKG_BUILD_DIR)/app/monitor
	$(CP) ./app/* $(PKG_BUILD_DIR)/app/monitor/
	sed -i "/^apps = \[/a\        'monitor'," $(PKG_BUILD_DIR)/app/meson.build
endef

MESON_ARGS+= -Ddefault_library=static -Denable_libs=ethdev \
	-Denable_drivers=bus/vdev,mempool/ring,net/af_packet \
	-Denable_apps=monitor -Dtests=false -Dmax_numa_nodes=1 -Dmax_lcores=8
TARGET_CFLAGS += -D_GNU_SOURCE

define Build/Configure
	$(call Meson/CreateNativeFile,$(PKG_BUILD_DIR)/openwrt-native.txt)
	$(call Meson/CreateCrossFile,$(PKG_BUILD_DIR)/openwrt-cross.txt)
	echo "platform = 'generic'" >> $(PKG_BUILD_DIR)/openwrt-cross.txt
	$(call Meson,setup --buildtype plain --native-file $(PKG_BUILD_DIR)/openwrt-native.txt \
		--cross-file $(PKG_BUILD_DIR)/openwrt-cross.txt $(MESON_ARGS) \
		$(MESON_BUILD_DIR) $(PKG_BUILD_DIR),$(MESON_VARS))
endef

define Build/Compile
	$(call Build/Compile/Meson,app/dpdk-monitor)
endef

define Build/Install
endef

define Package/dpdk/conffiles
/etc/dpdk-flow.rules
endef

define Package/dpdk/install
	$(INSTALL_DIR) $(1)/etc
	$(INSTALL_CONF) ./flow.rules $(1)/etc/dpdk-flow.rules
	$(INSTALL_DIR) $(1)/usr/sbin
	$(INSTALL_BIN) $(MESON_BUILD_DIR)/app/dpdk-monitor $(1)/usr/sbin/dpdk
endef
$(eval $(call BuildPackage,dpdk))
