################################################################################
#
# linksave
#
################################################################################

# Upstream release binary (aarch64, GPL-3.0). The China branch ships it in the
# image; WebDAV settings stay in /data/linksave/Config/config.toml.
LINKSAVE_VERSION = 0.0.10
LINKSAVE_SOURCE = linksave-v$(LINKSAVE_VERSION)-linux-aarch64.tar.gz
LINKSAVE_SITE = https://github.com/luguiyi/LinkSave/releases/download/v$(LINKSAVE_VERSION)
LINKSAVE_LICENSE = GPL-3.0
LINKSAVE_LICENSE_FILES = LICENSE

define LINKSAVE_INSTALL_TARGET_CMDS
	$(INSTALL) -D -m 0755 $(@D)/linksave $(TARGET_DIR)/usr/bin/linksave
	$(INSTALL) -D -m 0644 $(@D)/LICENSE $(TARGET_DIR)/usr/share/licenses/linksave/LICENSE
endef

$(eval $(generic-package))
