// linksave-ui.cpp — BananaOS pixel UI for LinkSave, same frame as syncthing-ui
// Author: Zhimiao
// Build (device): aarch64-linux-gnu-g++ -O2 -std=c++17 linksave-ui.cpp -I/usr/include/libdrm -I/usr/include/freetype2 -ldrm -lfreetype -o linksave-ui
// Build (preview): g++ -O2 -std=c++17 -DPREVIEW_ONLY linksave-ui.cpp -I/usr/include/freetype2 -lfreetype -o linksave-ui-preview

#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>
#include <fstream>
#include <algorithm>
#include <iterator>
#include <unistd.h>
#include <fcntl.h>
#include <sys/stat.h>

#include <ft2build.h>
#include FT_FREETYPE_H

#ifndef PREVIEW_ONLY
#include <dirent.h>
#include <poll.h>
#include <sys/mman.h>
#include <linux/input.h>
#include <xf86drm.h>
#include <xf86drmMode.h>
#endif

static constexpr int W = 640;
static constexpr int H = 480;

struct Canvas {
    int w = W, h = H;
    std::vector<uint32_t> px;
    Canvas(int w_ = W, int h_ = H) : w(w_), h(h_), px(w_ * h_, 0xFF1A1B26) {}

    inline void blendPixel(int x, int y, uint32_t argb, uint8_t alpha) {
        if (x < 0 || x >= w || y < 0 || y >= h || alpha == 0) return;
        uint32_t &dst = px[y * w + x];
        if (alpha == 255) { dst = 0xFF000000 | (argb & 0xFFFFFF); return; }
        uint32_t sr = (argb >> 16) & 0xFF, sg = (argb >> 8) & 0xFF, sb = argb & 0xFF;
        uint32_t dr = (dst >> 16) & 0xFF, dg = (dst >> 8) & 0xFF, db = dst & 0xFF;
        uint32_t ia = 255 - alpha;
        uint32_t rr = (sr * alpha + dr * ia) / 255;
        uint32_t rg = (sg * alpha + dg * ia) / 255;
        uint32_t rb = (sb * alpha + db * ia) / 255;
        dst = 0xFF000000 | (rr << 16) | (rg << 8) | rb;
    }

    void fillRect(int x, int y, int rw, int rh, uint32_t col, uint8_t alpha = 255) {
        for (int j = std::max(0, y); j < std::min(h, y + rh); ++j)
            for (int i = std::max(0, x); i < std::min(w, x + rw); ++i)
                blendPixel(i, j, col, alpha);
    }

    void fillRoundRect(int x, int y, int rw, int rh, int r, uint32_t col, uint8_t alpha = 255) {
        for (int j = y; j < y + rh; ++j) {
            for (int i = x; i < x + rw; ++i) {
                int dx = 0, dy = 0;
                if (i < x + r) dx = (x + r) - i;
                else if (i >= x + rw - r) dx = i - (x + rw - r - 1);
                if (j < y + r) dy = (y + r) - j;
                else if (j >= y + rh - r) dy = j - (y + rh - r - 1);
                if (dx * dx + dy * dy <= r * r) blendPixel(i, j, col, alpha);
            }
        }
    }

    void strokeRoundRect(int x, int y, int rw, int rh, int r, int t, uint32_t col) {
        for (int j = y; j < y + rh; ++j) {
            for (int i = x; i < x + rw; ++i) {
                bool outer = true, inner = false;
                int dx = 0, dy = 0;
                if (i < x + r) dx = (x + r) - i;
                else if (i >= x + rw - r) dx = i - (x + rw - r - 1);
                if (j < y + r) dy = (y + r) - j;
                else if (j >= y + rh - r) dy = j - (y + rh - r - 1);
                if (dx * dx + dy * dy > r * r) outer = false;

                int ix = x + t, iy = y + t, iw = rw - 2 * t, ih = rh - 2 * t, ir = std::max(0, r - t);
                if (i >= ix && i < ix + iw && j >= iy && j < iy + ih) {
                    int idx = 0, idy = 0;
                    if (i < ix + ir) idx = (ix + ir) - i;
                    else if (i >= ix + iw - ir) idx = i - (ix + iw - ir - 1);
                    if (j < iy + ir) idy = (iy + ir) - j;
                    else if (j >= iy + ih - ir) idy = j - (iy + ih - ir - 1);
                    if (idx * idx + idy * idy <= ir * ir) inner = true;
                }
                if (outer && !inner) blendPixel(i, j, col, 255);
            }
        }
    }
};

static std::vector<uint32_t> utf8Decode(const std::string &s) {
    std::vector<uint32_t> out;
    size_t i = 0;
    while (i < s.size()) {
        uint8_t c = (uint8_t)s[i];
        uint32_t cp = 0;
        if (c < 0x80) { cp = c; i += 1; }
        else if ((c & 0xE0) == 0xC0 && i + 1 < s.size()) { cp = ((c & 0x1F) << 6) | (s[i+1] & 0x3F); i += 2; }
        else if ((c & 0xF0) == 0xE0 && i + 2 < s.size()) { cp = ((c & 0x0F) << 12) | ((s[i+1] & 0x3F) << 6) | (s[i+2] & 0x3F); i += 3; }
        else if ((c & 0xF8) == 0xF0 && i + 3 < s.size()) { cp = ((c & 0x07) << 18) | ((s[i+1] & 0x3F) << 12) | ((s[i+2] & 0x3F) << 6) | (s[i+3] & 0x3F); i += 4; }
        else { i += 1; continue; }
        out.push_back(cp);
    }
    return out;
}

struct Font {
    FT_Library lib = nullptr;
    FT_Face face = nullptr;
    bool load(const std::string &path) {
        if (FT_Init_FreeType(&lib) != 0) return false;
        if (FT_New_Face(lib, path.c_str(), 0, &face) != 0) return false;
        return true;
    }
    int measure(const std::string &text, int px) {
        if (!face) return 0;
        FT_Set_Pixel_Sizes(face, 0, px);
        int w = 0;
        for (uint32_t cp : utf8Decode(text)) {
            if (FT_Load_Char(face, cp, FT_LOAD_DEFAULT) == 0)
                w += face->glyph->advance.x >> 6;
        }
        return w;
    }
    void draw(Canvas &cv, const std::string &text, int x, int y, int px, uint32_t col, bool center = false) {
        if (!face) return;
        FT_Set_Pixel_Sizes(face, 0, px);
        if (center) x -= measure(text, px) / 2;
        int penX = x;
        int baseY = y + px;
        for (uint32_t cp : utf8Decode(text)) {
            if (FT_Load_Char(face, cp, FT_LOAD_RENDER) != 0) continue;
            FT_GlyphSlot g = face->glyph;
            int gx = penX + g->bitmap_left;
            int gy = baseY - g->bitmap_top;
            for (unsigned row = 0; row < g->bitmap.rows; ++row)
                for (unsigned col_i = 0; col_i < g->bitmap.width; ++col_i)
                    cv.blendPixel(gx + col_i, gy + row, col, g->bitmap.buffer[row * g->bitmap.pitch + col_i]);
            penX += g->advance.x >> 6;
        }
    }
};

enum class Phase { Unconfigured, Ready, Syncing, Ok, Conflict, Failed, Blocked };

// 家庭服务器的配对写在 /data/banana/romsync.json。令牌非空表示已经配对。
static bool homeServerPaired() {
    std::ifstream in("/data/banana/romsync.json");
    if (!in) return false;
    std::string s((std::istreambuf_iterator<char>(in)), std::istreambuf_iterator<char>());
    s.erase(std::remove_if(s.begin(), s.end(), [](unsigned char c) { return c == ' ' || c == '\t' || c == '\n' || c == '\r'; }), s.end());
    auto p = s.find("\"token\":\"");
    return p != std::string::npos && p + 9 < s.size() && s[p + 9] != '"';
}

struct State {
    Phase phase = Phase::Unconfigured;
    std::string detail;
    std::string url;
};

static std::string field(const std::string &path, const char *key) {
    std::ifstream in(path);
    std::string prefix = std::string(key) + "=";
    std::string line;
    while (std::getline(in, line)) {
        if (line.compare(0, prefix.size(), prefix) == 0) return line.substr(prefix.size());
    }
    return "";
}

static std::string configUrl() {
    std::ifstream in("/data/linksave/Config/config.toml");
    std::string line;
    while (std::getline(in, line)) {
        auto p = line.find_first_not_of(" \t");
        if (p == std::string::npos || line.compare(p, 3, "url") != 0) continue;
        auto q1 = line.find('"', p);
        if (q1 == std::string::npos) continue;
        auto q2 = line.find('"', q1 + 1);
        if (q2 == std::string::npos) continue;
        auto url = line.substr(q1 + 1, q2 - q1 - 1);
        if (url != "https://nas.example.com/dav") return url;
    }
    return "";
}

static State queryState() {
    State st;
    st.url = configUrl();
    bool hasUrl = st.url.find("://") != std::string::npos;
    if (homeServerPaired()) {
        st.phase = Phase::Blocked;
        st.detail = "家庭服务器已配对，LinkSave 已停用";
        if (!hasUrl) st.url = "与家庭服务器不能同时使用";
        return st;
    }
    std::string status = field("/data/linksave/last-result.txt", "status");
    st.detail = field("/data/linksave/last-result.txt", "detail");
    if (!hasUrl) {
        st.phase = Phase::Unconfigured;
        if (st.detail.empty()) st.detail = "请在电脑上编辑 /data/linksave/Config/config.toml";
        st.url = hasUrl ? st.url : "尚未填写 WebDAV";
        return st;
    }
    if (status == "unconfigured") st.detail.clear();
    if (status == "conflict") st.phase = Phase::Conflict;
    else if (status == "error") st.phase = Phase::Failed;
    else if (status == "ok") st.phase = Phase::Ok;
    else st.phase = Phase::Ready;
    if (st.detail.empty()) st.detail = "按 A 同步游戏内存档";
    return st;
}

static void renderUI(Canvas &cv, Font &font, const State &st) {
    cv.fillRect(0, 0, cv.w, cv.h, 0x1E2233);
    for (int y = 0; y < cv.h; y += 16) cv.fillRect(0, y, cv.w, 1, 0x252A40);
    for (int x = 0; x < cv.w; x += 16) cv.fillRect(x, 0, 1, cv.h, 0x252A40);

    cv.fillRoundRect(24, 24, 592, 432, 14, 0x24283B, 240);
    cv.strokeRoundRect(24, 24, 592, 432, 14, 2, 0x565F89);

    cv.fillRoundRect(44, 44, 552, 62, 10, 0x1A1E2E);
    cv.strokeRoundRect(44, 44, 552, 62, 10, 2, 0x3B4261);
    font.draw(cv, "LinkSave 存档同步", 64, 56, 24, 0xF5C542);
    font.draw(cv, "上游 luguiyi/LinkSave", 392, 66, 14, 0x9AA5CE);

    bool accent = st.phase == Phase::Ok || st.phase == Phase::Syncing;
    uint32_t border = accent ? 0x41A6B5 : (st.phase == Phase::Conflict || st.phase == Phase::Failed ? 0xE0AF68 : 0x3B4261);
    cv.fillRoundRect(44, 126, 552, 224, 12, 0x1A1E2E);
    cv.strokeRoundRect(44, 126, 552, 224, 12, 2, border);

    const char *pill = "○ 未配置";
    uint32_t pillBg = 0x33384D, pillEdge = 0x565F89, pillFg = 0xA9B1D6;
    const char *aside = "配置还在卡上";
    if (st.phase == Phase::Ready) { pill = "○ 就绪"; aside = "只同步游戏内存档"; }
    else if (st.phase == Phase::Syncing) { pill = "● 同步中"; pillBg = 0x1F4D3A; pillEdge = 0x4FD6BE; pillFg = 0x73DACA; aside = "请稍候"; }
    else if (st.phase == Phase::Ok) { pill = "● 已完成"; pillBg = 0x1F4D3A; pillEdge = 0x4FD6BE; pillFg = 0x73DACA; aside = "可按 B 返回"; }
    else if (st.phase == Phase::Conflict) { pill = "● 有冲突"; pillBg = 0x4A3B1F; pillEdge = 0xE0AF68; pillFg = 0xE0AF68; aside = "两边都改过"; }
    else if (st.phase == Phase::Failed) { pill = "● 失败"; pillBg = 0x4A2A32; pillEdge = 0xF7768E; pillFg = 0xF7768E; aside = "没有写入"; }
    else if (st.phase == Phase::Blocked) { pill = "● 已停用"; pillBg = 0x4A3B1F; pillEdge = 0xE0AF68; pillFg = 0xE0AF68; aside = "请只留一个"; }

    cv.fillRoundRect(68, 150, 168, 36, 18, pillBg);
    cv.strokeRoundRect(68, 150, 168, 36, 18, 2, pillEdge);
    font.draw(cv, pill, 152, 157, 18, pillFg, true);
    font.draw(cv, aside, 254, 159, 16, 0x9AA5CE);

    cv.fillRoundRect(68, 206, 504, 62, 10, 0x24283B);
    cv.strokeRoundRect(68, 206, 504, 62, 10, 1, 0x414868);
    font.draw(cv, "WebDAV 地址（在电脑上写入配置文件）", 84, 214, 14, 0x9AA5CE);
    int urlPx = font.measure(st.url, 18) > 470 ? 14 : 18;
    uint32_t urlCol = st.phase == Phase::Unconfigured ? 0x787C99 : 0xF5C542;
    font.draw(cv, st.url, 84, 236, urlPx, urlCol);

    if (st.phase == Phase::Blocked) {
        font.draw(cv, "家庭服务器已配对，LinkSave 不再同步", 68, 286, 15, 0xE0AF68);
        font.draw(cv, "两边都会改游戏内存档，请只留一个", 68, 312, 14, 0xC0CAF5);
    } else if (st.phase == Phase::Conflict) {
        font.draw(cv, st.detail.empty() ? "有存档两边都改过" : st.detail, 68, 286, 15, 0xC0CAF5);
        font.draw(cv, "按 A 上传本地，按 X 或 Y 改为下载云端", 68, 312, 14, 0x787C99);
    } else if (st.phase == Phase::Unconfigured) {
        font.draw(cv, "配置文件：/data/linksave/Config/config.toml", 68, 286, 15, 0xC0CAF5);
        font.draw(cv, "填好 url、用户名和密码后，再回来按 A", 68, 312, 14, 0x787C99);
    } else {
        font.draw(cv, st.detail, 68, 286, 15, 0xC0CAF5);
        font.draw(cv, "即时存档留在掌机，不上传。NDS 同步 .sav", 68, 312, 14, 0x787C99);
    }
    font.draw(cv, "不要和「家庭服务器」同时开", 68, 336, 14, 0xE0AF68);

    cv.fillRoundRect(44, 376, 264, 52, 10, 0xF5C542);
    const char *a = "[A]  立即同步";
    if (st.phase == Phase::Syncing) a = "[A]  同步中";
    else if (st.phase == Phase::Conflict) a = "[A]  上传本地";
    else if (st.phase == Phase::Unconfigured) a = "[A]  尚未配置";
    else if (st.phase == Phase::Blocked) a = "[A]  已停用";
    font.draw(cv, a, 176, 390, 20, 0x1A1B26, true);

    cv.fillRoundRect(332, 376, 264, 52, 10, 0x2F3549);
    cv.strokeRoundRect(332, 376, 264, 52, 10, 2, 0x7AA2F7);
    font.draw(cv, "[B]  返回主菜单", 464, 390, 20, 0xE0E6FF, true);
}

static void savePPM(const Canvas &cv, const std::string &path) {
    FILE *f = fopen(path.c_str(), "wb");
    if (!f) return;
    fprintf(f, "P6\n%d %d\n255\n", cv.w, cv.h);
    for (uint32_t p : cv.px) {
        uint8_t rgb[3] = { uint8_t((p >> 16) & 0xFF), uint8_t((p >> 8) & 0xFF), uint8_t(p & 0xFF) };
        fwrite(rgb, 1, 3, f);
    }
    fclose(f);
}

static std::string findFont() {
    const char *paths[] = {
        "/usr/share/banana/rnds/fonts/fusion-pixel-12px-proportional-zh_hans.ttf",
        "/data/linksave/fusion-pixel-12px-proportional-zh_hans.ttf",
        "ui/assets/rnds/fonts/fusion-pixel-12px-proportional-zh_hans.ttf",
    };
    struct stat sb;
    for (auto p : paths) if (stat(p, &sb) == 0) return p;
    return paths[0];
}

static State previewState(const std::string &name) {
    State st;
    st.url = "https://dav.example.com/dav";
    st.detail = "已同步 12 个游戏内存档";
    if (name == "syncing") { st.phase = Phase::Syncing; st.detail = "正在比对存档"; }
    else if (name == "conflict") { st.phase = Phase::Conflict; st.detail = "2 个存档两边都改过"; }
    else if (name == "unconfigured") { st.phase = Phase::Unconfigured; st.url = "尚未填写 WebDAV"; st.detail = "请编辑配置文件"; }
    else if (name == "error") { st.phase = Phase::Failed; st.detail = "网络没有连上"; }
    else if (name == "ok") st.phase = Phase::Ok;
    else { st.phase = Phase::Ready; st.detail = "按 A 同步游戏内存档"; }
    return st;
}

int main(int argc, char **argv) {
    if (argc >= 2 && std::string(argv[1]) == "--version") {
        printf("linksave-ui\n");
        return 0;
    }
    Font font;
    if (!font.load(findFont())) {
        fprintf(stderr, "Failed to load font\n");
        return 1;
    }

    if (argc >= 3 && std::string(argv[1]) == "--preview") {
        Canvas cv;
        renderUI(cv, font, previewState(argc >= 4 ? argv[3] : "ready"));
        savePPM(cv, argv[2]);
        return 0;
    }

#ifndef PREVIEW_ONLY
    int drmFd = open("/dev/dri/card0", O_RDWR | O_CLOEXEC);
    if (drmFd < 0) drmFd = open("/dev/dri/card1", O_RDWR | O_CLOEXEC);
    if (drmFd < 0) return 1;

    drmModeRes *res = drmModeGetResources(drmFd);
    drmModeConnector *conn = nullptr;
    for (int i = 0; res && i < res->count_connectors; ++i) {
        drmModeConnector *c = drmModeGetConnector(drmFd, res->connectors[i]);
        if (c && c->connection == DRM_MODE_CONNECTED && c->count_modes > 0) { conn = c; break; }
        if (c) drmModeFreeConnector(c);
    }
    if (!conn) return 1;

    drmModeEncoder *enc = conn->encoder_id ? drmModeGetEncoder(drmFd, conn->encoder_id) : nullptr;
    uint32_t crtcId = enc ? enc->crtc_id : (res->count_crtcs > 0 ? res->crtcs[0] : 0);
    drmModeModeInfo mode = conn->modes[0];
    drmModeCrtc *savedCrtc = drmModeGetCrtc(drmFd, crtcId);

    drm_mode_create_dumb creq{};
    creq.width = mode.hdisplay;
    creq.height = mode.vdisplay;
    creq.bpp = 32;
    drmIoctl(drmFd, DRM_IOCTL_MODE_CREATE_DUMB, &creq);
    uint32_t fbId = 0;
    drmModeAddFB(drmFd, creq.width, creq.height, 24, 32, creq.pitch, creq.handle, &fbId);
    drm_mode_map_dumb mreq{};
    mreq.handle = creq.handle;
    drmIoctl(drmFd, DRM_IOCTL_MODE_MAP_DUMB, &mreq);
    uint8_t *fbMap = (uint8_t *)mmap(nullptr, creq.size, PROT_READ | PROT_WRITE, MAP_SHARED, drmFd, mreq.offset);

    auto blit = [&](const Canvas &cv) {
        for (int y = 0; y < (int)creq.height; ++y) {
            int sy = y * cv.h / (int)creq.height;
            uint32_t *row = (uint32_t *)(fbMap + y * creq.pitch);
            for (int x = 0; x < (int)creq.width; ++x) {
                int sx = x * cv.w / (int)creq.width;
                row[x] = cv.px[sy * cv.w + sx];
            }
        }
        drmModeSetCrtc(drmFd, crtcId, fbId, 0, 0, &conn->connector_id, 1, &mode);
    };

    std::vector<pollfd> fds;
    DIR *d = opendir("/dev/input");
    if (d) {
        while (auto *e = readdir(d)) {
            if (strncmp(e->d_name, "event", 5) == 0) {
                std::string p = std::string("/dev/input/") + e->d_name;
                int fd = open(p.c_str(), O_RDONLY | O_NONBLOCK);
                if (fd >= 0) fds.push_back({fd, POLLIN, 0});
            }
        }
        closedir(d);
    }

    Canvas cv;
    State st = queryState();
    renderUI(cv, font, st);
    blit(cv);

    auto runSync = [&](const char *mode) {
        st.phase = Phase::Syncing;
        st.detail = "正在比对存档";
        renderUI(cv, font, st);
        blit(cv);
        const char *script = "/usr/share/banana/linksave/sync.sh";
        struct stat sb;
        if (stat(script, &sb) != 0) script = "/data/linksave/sync.sh";
        std::string cmd = std::string("sh ") + script + " " + mode + " >/dev/null 2>&1";
        system(cmd.c_str());
        st = queryState();
        renderUI(cv, font, st);
        blit(cv);
    };

    bool quit = false;
    while (!quit) {
        int r = poll(fds.data(), fds.size(), 1000);
        if (r > 0) {
            for (auto &pf : fds) {
                if (!(pf.revents & POLLIN)) continue;
                input_event ev;
                while (read(pf.fd, &ev, sizeof(ev)) == sizeof(ev)) {
                    if (ev.type != EV_KEY || ev.value != 1) continue;
                    if (ev.code == BTN_SOUTH || ev.code == KEY_ESC || ev.code == KEY_BACKSPACE) quit = true;
                    else if (st.phase != Phase::Syncing && st.phase != Phase::Blocked && (ev.code == BTN_EAST || ev.code == KEY_ENTER)) {
                        if (st.phase == Phase::Unconfigured) break;
                        runSync(st.phase == Phase::Conflict ? "upload" : "sync");
                    } else if (st.phase == Phase::Conflict &&
                               (ev.code == BTN_NORTH || ev.code == BTN_WEST || ev.code == BTN_X || ev.code == KEY_X || ev.code == KEY_Y)) {
                        runSync("download");
                    }
                }
            }
        }
    }

    for (auto &pf : fds) close(pf.fd);
    if (savedCrtc) {
        drmModeSetCrtc(drmFd, savedCrtc->crtc_id, savedCrtc->buffer_id, savedCrtc->x, savedCrtc->y, &conn->connector_id, 1, &savedCrtc->mode);
        drmModeFreeCrtc(savedCrtc);
    }
    munmap(fbMap, creq.size);
    drmModeRmFB(drmFd, fbId);
    drm_mode_destroy_dumb dreq{creq.handle};
    drmIoctl(drmFd, DRM_IOCTL_MODE_DESTROY_DUMB, &dreq);
    close(drmFd);
#endif
    return 0;
}
