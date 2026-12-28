# SPDX-License-Identifier: GPL-2.0-only
include $(TOPDIR)/rules.mk
PKG_NAME:=luci-app-dpdk
PKG_VERSION:=1.0
PKG_RELEASE:=76
PKG_LICENSE:=GPL-2.0-only
PKG_BUILD_DEPENDS:=mtk-rate-history
PKG_FILE_DEPENDS:=$(CURDIR)/htdocs $(CURDIR)/root $(CURDIR)/src
include $(INCLUDE_DIR)/package.mk

define Package/luci-app-dpdk
  SECTION:=luci
  CATEGORY:=LuCI
  SUBMENU:=3. Applications
  TITLE:=LuCI MTK DPDK
  DEPENDS:=@TARGET_mediatek @aarch64 +mtk-rate-history +luci-base +rpcd +libjson-c +libubus +libubox +python3-light +python3-ctypes +dpdk +ip-full
endef

define Build/Prepare
	mkdir -p $(PKG_BUILD_DIR)
	$(CP) ./src/* $(PKG_BUILD_DIR)/
endef

define Build/Compile
	$(TARGET_CC) $(TARGET_CPPFLAGS) $(TARGET_CFLAGS) -std=gnu11 -Wall -Wextra -fPIC -shared \
		-o $(PKG_BUILD_DIR)/luci-dpdk-ppe.so $(PKG_BUILD_DIR)/ppe.c $(TARGET_LDFLAGS)
	$(TARGET_CC) $(TARGET_CPPFLAGS) $(TARGET_CFLAGS) -std=gnu11 -Wall -Wextra -DDPDK_RADIO=0 \
		-o $(PKG_BUILD_DIR)/luci.dpdk $(PKG_BUILD_DIR)/status.c $(TARGET_LDFLAGS) -ljson-c -lubus -lubox
	$(TARGET_CC) $(TARGET_CPPFLAGS) $(TARGET_CFLAGS) -std=gnu11 -Wall -Wextra -DDPDK_RADIO=0 -DRATES_ONLY=1 \
		-o $(PKG_BUILD_DIR)/luci.dpdk.rates $(PKG_BUILD_DIR)/status.c $(TARGET_LDFLAGS) -ljson-c -lubus -lubox
endef

define Package/luci-app-dpdk/install
	$(INSTALL_DIR) $(1)/www/luci-static/resources/view/mtk $(1)/usr/libexec/rpcd $(1)/etc/init.d
	$(INSTALL_DIR) $(1)/usr/share/luci/menu.d $(1)/usr/share/rpcd/acl.d
	$(INSTALL_DATA) ./htdocs/luci-static/resources/view/mtk/dpdk.js $(1)/www/luci-static/resources/view/mtk/
	$(INSTALL_DATA) ./htdocs/luci-static/resources/view/mtk/dpdk.css $(1)/www/luci-static/resources/view/mtk/
	$(INSTALL_DATA) ./root/usr/share/luci/menu.d/*.json $(1)/usr/share/luci/menu.d/
	$(INSTALL_DATA) ./root/usr/share/rpcd/acl.d/*.json $(1)/usr/share/rpcd/acl.d/
	$(INSTALL_BIN) $(PKG_BUILD_DIR)/luci-dpdk-ppe.so $(1)/usr/libexec/
	$(INSTALL_BIN) ./root/usr/libexec/rpcd/luci.dpdk $(1)/usr/libexec/luci.dpdk-control
	$(INSTALL_BIN) $(PKG_BUILD_DIR)/luci.dpdk $(1)/usr/libexec/rpcd/
	$(INSTALL_BIN) $(PKG_BUILD_DIR)/luci.dpdk.rates $(1)/usr/libexec/rpcd/
	$(INSTALL_DIR) $(1)/etc/uci-defaults
	$(INSTALL_BIN) ./root/etc/uci-defaults/95-dpdk-monitor $(1)/etc/uci-defaults/
	$(INSTALL_DIR) $(1)/lib/upgrade/keep.d
	$(INSTALL_DATA) ./root/lib/upgrade/keep.d/luci-app-dpdk $(1)/lib/upgrade/keep.d/
	$(INSTALL_BIN) ./root/etc/init.d/dpdk $(1)/etc/init.d/
	$(INSTALL_BIN) ./root/etc/init.d/dpdk-policy $(1)/etc/init.d/
	$(INSTALL_BIN) ./root/usr/libexec/dpdk-policy $(1)/usr/libexec/
endef

$(eval $(call BuildPackage,luci-app-dpdk))
