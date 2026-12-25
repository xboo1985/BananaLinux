# Corresponding source: https://github.com/xboo1985/easyrpg-banana/releases/tag/v0.7.1
BANANA_EASYRPG_VERSION = 0.7.1
BANANA_EASYRPG_SOURCE = EasyRPG-v$(BANANA_EASYRPG_VERSION)-BananaOS-aarch64.zip
BANANA_EASYRPG_SITE = https://github.com/xboo1985/easyrpg-banana/releases/download/v$(BANANA_EASYRPG_VERSION)
BANANA_EASYRPG_LICENSE = GPL-3.0
BANANA_EASYRPG_LICENSE_FILES = apps/easyrpg/assets/LICENSE

# Python respects the UTF-8 flag on the Chinese cover filenames.
define BANANA_EASYRPG_EXTRACT_CMDS
	LC_ALL=C.UTF-8 python3 -m zipfile -e $(BANANA_EASYRPG_DL_DIR)/$(BANANA_EASYRPG_SOURCE) $(@D)
endef

define BANANA_EASYRPG_INSTALL_TARGET_CMDS
	mkdir -p $(TARGET_DIR)/usr/share/banana/easyrpg
	cp -a $(@D)/apps/easyrpg/. $(TARGET_DIR)/usr/share/banana/easyrpg/
	$(INSTALL) -m 0644 $(BR2_EXTERNAL_BANANA_PATH)/package/banana-easyrpg/commit-cache.py $(TARGET_DIR)/usr/share/banana/easyrpg/bin/
	$(INSTALL) -D -m 0644 $(@D)/apps/easyrpg/assets/icon.png $(TARGET_DIR)/usr/share/banana/cn-icons/EasyRPG.png
endef

$(eval $(generic-package))
