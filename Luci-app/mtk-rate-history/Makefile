# SPDX-License-Identifier: GPL-2.0-only
include $(TOPDIR)/rules.mk
PKG_NAME:=mtk-rate-history
PKG_VERSION:=1.0
PKG_RELEASE:=4
PKG_LICENSE:=GPL-2.0-only
PKG_FILE_DEPENDS:=$(CURDIR)/src $(CURDIR)/files
include $(INCLUDE_DIR)/package.mk

define Package/mtk-rate-history
  SECTION:=utils
  CATEGORY:=Utilities
  TITLE:=Shared MTK interface and AES-GCM rate history
  DEPENDS:=@TARGET_mediatek @aarch64 +libgcc
endef

define Build/Compile
	$(TARGET_CC) $(TARGET_CPPFLAGS) $(TARGET_CFLAGS) -std=c11 -Wall -Wextra \
		-o $(PKG_BUILD_DIR)/mtk-rate-history $(PKG_BUILD_DIR)/history.c $(TARGET_LDFLAGS)
	$(TARGET_CC) $(TARGET_CPPFLAGS) $(TARGET_CFLAGS) -std=c11 -Wall -Wextra \
		-o $(PKG_BUILD_DIR)/mtk-rate-read $(PKG_BUILD_DIR)/reader.c $(TARGET_LDFLAGS)
endef

# In-process readers and the CLI share the same ring layout and locking.
define Build/InstallDev
	$(INSTALL_DIR) $(1)/usr/include/mtk-read
	$(INSTALL_DATA) $(PKG_BUILD_DIR)/*.h $(1)/usr/include/mtk-read/
endef

define Package/mtk-rate-history/install
	$(INSTALL_DIR) $(1)/usr/libexec $(1)/etc/init.d
	$(INSTALL_BIN) $(PKG_BUILD_DIR)/mtk-rate-history $(1)/usr/libexec/
	$(INSTALL_BIN) $(PKG_BUILD_DIR)/mtk-rate-read $(1)/usr/libexec/
	$(INSTALL_DATA) ./files/mtk_history.py $(1)/usr/libexec/
	$(INSTALL_BIN) ./files/mtk-rate-history $(1)/etc/init.d/
endef

$(eval $(call BuildPackage,mtk-rate-history))
