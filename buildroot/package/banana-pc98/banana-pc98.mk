BANANA_PC98_VERSION = 1.0.2
BANANA_PC98_SOURCE = bananos-pc98-$(BANANA_PC98_VERSION)-aarch64.zip
BANANA_PC98_SITE = https://github.com/zjz1012/bananos-pc98/releases/download/v$(BANANA_PC98_VERSION)
BANANA_PC98_LICENSE = GPL-2.0+
BANANA_PC98_LICENSE_FILES = bananos-pc98/LICENSE

define BANANA_PC98_EXTRACT_CMDS
	python3 -m zipfile -e $(BANANA_PC98_DL_DIR)/$(BANANA_PC98_SOURCE) $(@D)
endef

define BANANA_PC98_INSTALL_TARGET_CMDS
	mkdir -p $(TARGET_DIR)/usr/share/banana/pc98
	cp -a $(@D)/bananos-pc98/. $(TARGET_DIR)/usr/share/banana/pc98/
	$(INSTALL) -D -m 0644 $(@D)/bananos-pc98/assets/icon-256.png $(TARGET_DIR)/usr/share/banana/cn-icons/BananOS-PC98.png
endef

$(eval $(generic-package))
