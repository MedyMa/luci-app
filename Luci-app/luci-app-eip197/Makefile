# SPDX-License-Identifier: GPL-2.0-only
include $(TOPDIR)/rules.mk
PKG_NAME:=luci-app-eip197
PKG_VERSION:=1.0
PKG_RELEASE:=3
PKG_LICENSE:=GPL-2.0-only
PKG_FILE_DEPENDS:=$(CURDIR)/htdocs $(CURDIR)/root
include $(INCLUDE_DIR)/package.mk

define Package/luci-app-eip197
  SECTION:=luci
  CATEGORY:=LuCI
  SUBMENU:=3. Applications
  TITLE:=LuCI MTK EIP-197
  DEPENDS:=@TARGET_mediatek @aarch64 +luci-base +rpcd +python3-light +python3-openssl +ubox +kmod-tls
  PKGARCH:=all
endef

define Build/Prepare
	mkdir -p $(PKG_BUILD_DIR)
endef
define Build/Compile
endef

define Package/luci-app-eip197/install
	$(INSTALL_DIR) $(1)/www/luci-static/resources/view/mtk $(1)/usr/libexec/rpcd
	$(INSTALL_DIR) $(1)/usr/share/luci/menu.d $(1)/usr/share/rpcd/acl.d
	$(INSTALL_DATA) ./htdocs/luci-static/resources/view/mtk/eip197.js $(1)/www/luci-static/resources/view/mtk/
	$(INSTALL_DATA) ./htdocs/luci-static/resources/view/mtk/eip197.css $(1)/www/luci-static/resources/view/mtk/
	$(INSTALL_DATA) ./root/usr/share/luci/menu.d/*.json $(1)/usr/share/luci/menu.d/
	$(INSTALL_DATA) ./root/usr/share/rpcd/acl.d/*.json $(1)/usr/share/rpcd/acl.d/
	$(INSTALL_BIN) ./root/usr/libexec/rpcd/luci.eip197 $(1)/usr/libexec/rpcd/
endef

$(eval $(call BuildPackage,luci-app-eip197))
