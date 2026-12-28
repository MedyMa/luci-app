# SPDX-License-Identifier: GPL-2.0-only
include $(TOPDIR)/rules.mk
PKG_NAME:=luci-app-eip197
PKG_VERSION:=1.0
PKG_RELEASE:=43
PKG_LICENSE:=GPL-2.0-only
PKG_BUILD_DEPENDS:=mtk-rate-history
PKG_FILE_DEPENDS:=$(CURDIR)/htdocs $(CURDIR)/root $(CURDIR)/src
include $(INCLUDE_DIR)/package.mk

define Package/luci-app-eip197
  SECTION:=luci
  CATEGORY:=LuCI
  SUBMENU:=3. Applications
  TITLE:=LuCI MTK EIP-197
  DEPENDS:=@TARGET_mediatek @aarch64 +mtk-rate-history +luci-base +rpcd +libjson-c +libuci +libopenssl +uci +python3-light +python3-openssl +ubox +kmod-tls
endef

define Build/Prepare
	mkdir -p $(PKG_BUILD_DIR)
	$(CP) ./src/* $(PKG_BUILD_DIR)/
endef

define Build/Compile
	$(TARGET_CC) $(TARGET_CPPFLAGS) $(TARGET_CFLAGS) -std=gnu11 -Wall -Wextra \
		-o $(PKG_BUILD_DIR)/luci.eip197 $(PKG_BUILD_DIR)/status.c $(TARGET_LDFLAGS) -ljson-c -luci -lcrypto
	$(TARGET_CC) $(TARGET_CPPFLAGS) $(TARGET_CFLAGS) -std=gnu11 -Wall -Wextra -DRATES_ONLY=1 \
		-o $(PKG_BUILD_DIR)/luci.eip197.rates $(PKG_BUILD_DIR)/status.c $(TARGET_LDFLAGS) -ljson-c -luci -lcrypto
endef

define Package/luci-app-eip197/conffiles
/etc/config/eip197
endef

# Only migrate installations predating the boot hook. An absent rc.d link
# on newer installations can mean that the operator disabled auto-restore.
define Package/luci-app-eip197/preinst
#!/bin/sh
if [ -z "$$IPKG_INSTROOT" ]; then
	rmdir /var/run/eip197-add-hook 2>/dev/null || true
	if [ ! -e /etc/init.d/eip197 ]; then
		mkdir /var/run/eip197-add-hook 2>/dev/null || true
	fi
fi
endef

define Package/luci-app-eip197/postinst
#!/bin/sh
if [ -z "$$IPKG_INSTROOT" ] && rmdir /var/run/eip197-add-hook 2>/dev/null; then
	/etc/init.d/eip197 enable
fi
endef

define Package/luci-app-eip197/install
	$(INSTALL_DIR) $(1)/lib/upgrade/keep.d
	$(INSTALL_DATA) ./root/lib/upgrade/keep.d/luci-app-eip197 $(1)/lib/upgrade/keep.d/
	$(INSTALL_DIR) $(1)/etc/config $(1)/etc/init.d
	$(INSTALL_CONF) ./root/etc/config/eip197 $(1)/etc/config/
	$(INSTALL_BIN) ./root/etc/init.d/eip197 $(1)/etc/init.d/
	$(INSTALL_DIR) $(1)/www/luci-static/resources/view/mtk $(1)/usr/libexec/rpcd
	$(INSTALL_DIR) $(1)/usr/share/luci/menu.d $(1)/usr/share/rpcd/acl.d
	$(INSTALL_DATA) ./htdocs/luci-static/resources/view/mtk/eip197.js $(1)/www/luci-static/resources/view/mtk/
	$(INSTALL_DATA) ./htdocs/luci-static/resources/view/mtk/eip197.css $(1)/www/luci-static/resources/view/mtk/
	$(INSTALL_DATA) ./root/usr/share/luci/menu.d/*.json $(1)/usr/share/luci/menu.d/
	$(INSTALL_DATA) ./root/usr/share/rpcd/acl.d/*.json $(1)/usr/share/rpcd/acl.d/
	$(INSTALL_BIN) ./root/usr/libexec/rpcd/luci.eip197 $(1)/usr/libexec/luci.eip197-control
	$(INSTALL_BIN) $(PKG_BUILD_DIR)/luci.eip197 $(1)/usr/libexec/rpcd/
	$(INSTALL_BIN) $(PKG_BUILD_DIR)/luci.eip197.rates $(1)/usr/libexec/rpcd/
endef

$(eval $(call BuildPackage,luci-app-eip197))
