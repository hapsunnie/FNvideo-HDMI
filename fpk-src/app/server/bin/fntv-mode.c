/* fntv-mode —— HDMI 输出模式读写（FNvideo-HDMI 2.1）
 *
 * 目的：播放前把显示模式切到与片源帧率整除的刷新档（23.976->24、25->50、30->60），
 * 让 mppvid 的 vsync 排程回到 1:1，播完按保存的状态还原。
 *
 * 不依赖 libdrm：只用内核 UAPI（/usr/include/drm/*.h）+ ioctl。
 *
 * 用法（root）：
 *   fntv-mode list                 列出当前连接器支持的模式（含实测 vrefresh）
 *   fntv-mode get                  打印当前 crtc 的模式
 *   fntv-mode set 1920x1080@24     切换（切之前自动存状态）
 *   fntv-mode restore              还原到 set 之前的状态
 *   fntv-mode best 23.976          按片源帧率挑最合适档位并切换（同分辨率优先）
 */
#define _GNU_SOURCE
#include <stdio.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <fcntl.h>
#include <errno.h>
#include <sys/ioctl.h>
#include <signal.h>

static volatile sig_atomic_t g_stop = 0;
static void on_term(int sig) { (void)sig; g_stop = 1; }
#include <drm/drm.h>
#include <drm/drm_mode.h>
#include <drm/drm_fourcc.h>

#define STATE_PATH "/vol1/@appdata/FNvideo-HDMI/mode.state"

static int xioctl(int fd, unsigned long req, void *arg)
{
    int r;
    do { r = ioctl(fd, req, arg); } while (r == -1 && errno == EINTR);
    return r;
}

static int open_card(char *path, size_t n)
{
    int i;
    for (i = 0; i < 4; i++) {
        snprintf(path, n, "/dev/dri/card%d", i);
        int fd = open(path, O_RDWR);
        if (fd >= 0)
            return fd;
    }
    return -1;
}

/* 多卡机器上 card0 可能没有连接器，逐个试 */
static int find_conn(int fd, struct drm_mode_get_connector *conn,
                     struct drm_mode_get_encoder *enc,
                     struct drm_mode_card_res *res_out);

static int open_display(char *path, size_t n, int *out_fd,
                        struct drm_mode_get_connector *conn,
                        struct drm_mode_get_encoder *enc)
{
    int i;
    for (i = 0; i < 4; i++) {
        snprintf(path, n, "/dev/dri/card%d", i);
        int fd = open(path, O_RDWR);
        if (fd < 0)
            continue;
        if (find_conn(fd, conn, enc, NULL) == 0) {
            *out_fd = fd;
            return 0;
        }
        close(fd);
    }
    return -1;
}

/* 找到第一个已连接且有模式的连接器 */
static int find_conn(int fd, struct drm_mode_get_connector *conn,
                     struct drm_mode_get_encoder *enc,
                     struct drm_mode_card_res *res_out)
{
    struct drm_mode_card_res res;
    uint32_t conns[32], crtcs[16];
    int i;

    memset(&res, 0, sizeof(res));
    res.connector_id_ptr = (uint64_t)(uintptr_t)conns;
    res.count_connectors = 32;
    res.crtc_id_ptr = (uint64_t)(uintptr_t)crtcs;
    res.count_crtcs = 16;
    if (xioctl(fd, DRM_IOCTL_MODE_GETRESOURCES, &res) < 0)
        return -1;

    for (i = 0; i < (int)res.count_connectors; i++) {
        struct drm_mode_modeinfo modes[64];
        uint64_t encs[8];
        memset(conn, 0, sizeof(*conn));
        conn->connector_id = conns[i];
        conn->modes_ptr = (uint64_t)(uintptr_t)modes;
        conn->count_modes = 64;
        conn->encoders_ptr = (uint64_t)(uintptr_t)encs;
        conn->count_encoders = 8;
        if (xioctl(fd, DRM_IOCTL_MODE_GETCONNECTOR, conn) < 0)
            continue;
        if (conn->connection != 1 || conn->count_modes == 0)
            continue;
        if (conn->connector_type != DRM_MODE_CONNECTOR_HDMIA &&
            conn->connector_type != DRM_MODE_CONNECTOR_HDMIB &&
            conn->connector_type != 1)   /* 1 = DRM_MODE_CONNECTOR_VGA 兜底 */
            continue;

        memset(enc, 0, sizeof(*enc));
        enc->encoder_id = conn->encoder_id;
        if (xioctl(fd, DRM_IOCTL_MODE_GETENCODER, enc) < 0)
            continue;
        if (enc->crtc_id == 0)
            continue;
        if (res_out)
            *res_out = res;
        return 0;
    }
    return -1;
}

static int get_conn(int fd, uint32_t conn_id, struct drm_mode_get_connector *conn,
                    struct drm_mode_modeinfo *modes, int maxmodes)
{
    memset(conn, 0, sizeof(*conn));
    conn->connector_id = conn_id;
    conn->modes_ptr = (uint64_t)(uintptr_t)modes;
    conn->count_modes = maxmodes;
    if (xioctl(fd, DRM_IOCTL_MODE_GETCONNECTOR, conn) < 0)
        return -1;
    return 0;
}

static int pick_mode(struct drm_mode_get_connector *conn,
                     struct drm_mode_modeinfo *modes,
                     int w, int h, double hz,
                     struct drm_mode_modeinfo *out)
{
    int i, best = -1;
    double bestd = 1e9;
    for (i = 0; i < (int)conn->count_modes; i++) {
        if (modes[i].hdisplay != w || modes[i].vdisplay != h)
            continue;
        double d = modes[i].vrefresh - hz;
        if (d < 0) d = -d;
        if (d < bestd) { bestd = d; best = i; }
    }
    if (best < 0)
        return -1;
    *out = modes[best];
    return 0;
}

static int save_state(uint32_t conn_id, uint32_t crtc_id, uint32_t fb_id,
                      struct drm_mode_modeinfo *m,
                      uint32_t new_fb, uint32_t new_handle)
{
    FILE *f = fopen(STATE_PATH, "w");
    if (!f)
        return -1;
    fprintf(f, "conn=%u\ncrtc=%u\nfb=%u\nmode=%s\nclock=%u\n"
               "hdisp=%u\nhsyncs=%u\nhsynce=%u\nhtot=%u\n"
               "vdisp=%u\nvsyncs=%u\nvsynce=%u\nvtot=%u\nflags=%u\n"
               "newfb=%u\nnewhandle=%u\n",
            conn_id, crtc_id, fb_id, m->name, m->clock,
            m->hdisplay, m->hsync_start, m->hsync_end, m->htotal,
            m->vdisplay, m->vsync_start, m->vsync_end, m->vtotal, m->flags,
            new_fb, new_handle);
    fclose(f);
    return 0;
}

static int load_state(uint32_t *conn_id, uint32_t *crtc_id, uint32_t *fb_id,
                      struct drm_mode_modeinfo *m,
                      uint32_t *new_fb, uint32_t *new_handle)
{
    FILE *f = fopen(STATE_PATH, "r");
    char key[32], name[64];
    if (!f)
        return -1;
    memset(m, 0, sizeof(*m));
    *new_fb = 0;
    *new_handle = 0;
    while (fscanf(f, "%31[^=]=%63s\n", key, name) == 2) {
        if (!strcmp(key, "conn")) *conn_id = atoi(name);
        else if (!strcmp(key, "crtc")) *crtc_id = atoi(name);
        else if (!strcmp(key, "fb")) *fb_id = atoi(name);
        else if (!strcmp(key, "mode")) snprintf(m->name, sizeof(m->name), "%s", name);
        else if (!strcmp(key, "clock")) m->clock = atoi(name);
        else if (!strcmp(key, "hdisp")) m->hdisplay = atoi(name);
        else if (!strcmp(key, "hsyncs")) m->hsync_start = atoi(name);
        else if (!strcmp(key, "hsynce")) m->hsync_end = atoi(name);
        else if (!strcmp(key, "htot")) m->htotal = atoi(name);
        else if (!strcmp(key, "vdisp")) m->vdisplay = atoi(name);
        else if (!strcmp(key, "vsyncs")) m->vsync_start = atoi(name);
        else if (!strcmp(key, "vsynce")) m->vsync_end = atoi(name);
        else if (!strcmp(key, "vtot")) m->vtotal = atoi(name);
        else if (!strcmp(key, "flags")) m->flags = atoi(name);
        else if (!strcmp(key, "newfb")) *new_fb = atoi(name);
        else if (!strcmp(key, "newhandle")) *new_handle = atoi(name);
    }
    fclose(f);
    return 0;
}

/* 建一个 dumb buffer 当扫描输出，返回 fb_id，handle 通过指针带回 */
static uint32_t make_fb(int fd, int w, int h, uint32_t *out_handle)
{
    struct drm_mode_create_dumb cd;
    struct drm_mode_fb_cmd2 fc;
    struct drm_mode_map_dumb md;

    memset(&cd, 0, sizeof(cd));
    cd.width = w; cd.height = h; cd.bpp = 32;
    if (xioctl(fd, DRM_IOCTL_MODE_CREATE_DUMB, &cd) < 0)
        return 0;

    memset(&md, 0, sizeof(md));
    md.handle = cd.handle;
    if (xioctl(fd, DRM_IOCTL_MODE_MAP_DUMB, &md) < 0) {
        struct drm_mode_destroy_dumb dd;
        memset(&dd, 0, sizeof(dd));
        dd.handle = cd.handle;
        xioctl(fd, DRM_IOCTL_MODE_DESTROY_DUMB, &dd);
        return 0;
    }

    memset(&fc, 0, sizeof(fc));
    fc.width = w; fc.height = h;
    fc.pixel_format = DRM_FORMAT_XRGB8888;
    fc.handles[0] = cd.handle;
    fc.pitches[0] = cd.pitch;
    fc.offsets[0] = 0;
    if (xioctl(fd, DRM_IOCTL_MODE_ADDFB2, &fc) < 0) {
        struct drm_mode_destroy_dumb dd;
        memset(&dd, 0, sizeof(dd));
        dd.handle = cd.handle;
        xioctl(fd, DRM_IOCTL_MODE_DESTROY_DUMB, &dd);
        return 0;
    }
    if (out_handle)
        *out_handle = cd.handle;
    return fc.fb_id;
}

static void destroy_dumb(int fd, uint32_t handle)
{
    struct drm_mode_destroy_dumb dd;
    if (!handle)
        return;
    memset(&dd, 0, sizeof(dd));
    dd.handle = handle;
    xioctl(fd, DRM_IOCTL_MODE_DESTROY_DUMB, &dd);
}

static int do_setcrtc(int fd, uint32_t crtc, uint32_t fb,
                      uint32_t conn_id, struct drm_mode_modeinfo *m)
{
    struct drm_mode_crtc c;
    uint32_t conns[1];
    conns[0] = conn_id;
    memset(&c, 0, sizeof(c));
    c.crtc_id = crtc;
    c.fb_id = fb;
    c.set_connectors_ptr = (uint64_t)(uintptr_t)conns;
    c.count_connectors = 1;
    c.mode = *m;
    c.mode_valid = 1;
    return xioctl(fd, DRM_IOCTL_MODE_SETCRTC, &c);
}

int main(int argc, char **argv)
{
    char card[64];
    int fd, w, h;
    double hz = 0;
    uint32_t conn_id = 0, crtc_id = 0, cur_fb = 0, new_fb, new_handle = 0;
    struct drm_mode_get_connector conn;
    struct drm_mode_get_encoder enc;
    struct drm_mode_modeinfo modes[64], want, want2;
    struct drm_mode_crtc cur;

    if (argc < 2) {
        fprintf(stderr, "usage: %s list|get|set WxH@HZ|best FPS|restore\n", argv[0]);
        return 2;
    }
    fd = open_card(card, sizeof(card));
    if (fd < 0) {
        fprintf(stderr, "no /dev/dri/card*\n");
        return 1;
    }
    close(fd);
    if (open_display(card, sizeof(card), &fd, &conn, &enc) < 0) {
        fprintf(stderr, "no connected hdmi connector on any card\n");
        return 1;
    }
    conn_id = conn.connector_id;
    crtc_id = enc.crtc_id;

    if (!strcmp(argv[1], "list")) {
        uint32_t saved_id = conn.connector_id;
        get_conn(fd, saved_id, &conn, modes, 64);
        printf("connector=%u crtc=%u modes=%u\n", conn_id, crtc_id, conn.count_modes);
        for (int i = 0; i < (int)conn.count_modes; i++)
            printf("  %-14s %3u Hz %s%s\n", modes[i].name, modes[i].vrefresh,
                   (modes[i].type & DRM_MODE_TYPE_PREFERRED) ? "PREFERRED " : "",
                   (modes[i].type & DRM_MODE_TYPE_DRIVER) ? "DRIVER" : "");
        memset(&cur, 0, sizeof(cur));
        cur.crtc_id = crtc_id;
        if (xioctl(fd, DRM_IOCTL_MODE_GETCRTC, &cur) == 0)
            printf("current: %s %u Hz fb=%u valid=%u\n", cur.mode.name,
                   cur.mode.vrefresh, cur.fb_id, cur.mode_valid);
        return 0;
    }

    if (!strcmp(argv[1], "get")) {
        memset(&cur, 0, sizeof(cur));
        cur.crtc_id = crtc_id;
        if (xioctl(fd, DRM_IOCTL_MODE_GETCRTC, &cur) < 0) {
            perror("getcrtc");
            return 1;
        }
        printf("current: %s %u Hz fb=%u valid=%u\n", cur.mode.name,
               cur.mode.vrefresh, cur.fb_id, cur.mode_valid);
        return 0;
    }

    if (!strcmp(argv[1], "restore")) {
        uint32_t sconn, scrtc, sfb, cfb, chandle;
        if (load_state(&sconn, &scrtc, &sfb, &want, &cfb, &chandle) < 0) {
            fprintf(stderr, "no state file %s\n", STATE_PATH);
            return 1;
        }
        if (do_setcrtc(fd, scrtc, sfb, sconn, &want) < 0) {
            perror("setcrtc(restore)");
            return 1;
        }
        destroy_dumb(fd, chandle);
        printf("restored: %s %u Hz\n", want.name, want.vrefresh);
        return 0;
    }

    if (!strcmp(argv[1], "hold")) {
        /* 切模式后常驻，直到收到 SIGTERM：进程活着才能压住 drm_lastclose 的恢复。
           切完先 DROP_MASTER，把 master 让给 mppvid；退出前再 SET_MASTER 还原。 */
        uint32_t sconn, scrtc, sfb, cfb, chandle;
        int w2 = 0, h2 = 0;
        double hz2 = 0;

        if (argc < 3) {
            fprintf(stderr, "usage: %s hold WxH@HZ | hold fps:<fps>\n", argv[0]);
            return 2;
        }
        if (!strncmp(argv[2], "fps:", 4)) {
            memset(&cur, 0, sizeof(cur));
            cur.crtc_id = crtc_id;
            if (xioctl(fd, DRM_IOCTL_MODE_GETCRTC, &cur) < 0)
                return 1;
            w2 = cur.mode.hdisplay;
            h2 = cur.mode.vdisplay;
            hz2 = atof(argv[2] + 4);
        } else if (sscanf(argv[2], "%dx%d@%lf", &w2, &h2, &hz2) != 3) {
            fprintf(stderr, "bad mode\n");
            return 2;
        }
        if (pick_mode(&conn, modes, w2, h2, hz2, &want) < 0) {
            fprintf(stderr, "no %dx%d @ ~%.2f Hz\n", w2, h2, hz2);
            return 3;
        }
        memset(&cur, 0, sizeof(cur));
        cur.crtc_id = crtc_id;
        xioctl(fd, DRM_IOCTL_MODE_GETCRTC, &cur);
        if (!cur.mode_valid)
            return 4;
        {
            uint32_t oc, ort, ofb, ocfb, oh;
            struct drm_mode_modeinfo om;
            if (load_state(&oc, &ort, &ofb, &om, &ocfb, &oh) == 0)
                destroy_dumb(fd, oh);
        }
        new_fb = make_fb(fd, want.hdisplay, want.vdisplay, &new_handle);
        if (!new_fb)
            return 1;
        if (do_setcrtc(fd, crtc_id, new_fb, conn_id, &want) < 0)
            return 1;
        save_state(conn_id, crtc_id, cur.fb_id, &cur.mode, new_fb, new_handle);
        printf("hold: %s %u Hz fb=%u\n", want.name, want.vrefresh, new_fb);
        fflush(stdout);

        ioctl(fd, DRM_IOCTL_DROP_MASTER, 0);      /* 让 mppvid 拿 master */
        signal(SIGTERM, on_term);
        signal(SIGINT, on_term);
        while (!g_stop)
            usleep(100000);

        ioctl(fd, DRM_IOCTL_SET_MASTER, 0);
        if (load_state(&sconn, &scrtc, &sfb, &want2, &cfb, &chandle) == 0) {
            do_setcrtc(fd, scrtc, sfb, sconn, &want2);
            destroy_dumb(fd, chandle);
            printf("hold: restored %s %u Hz\n", want2.name, want2.vrefresh);
        }
        return 0;
    }

    if (!strcmp(argv[1], "set") || !strcmp(argv[1], "best")) {
        int want_w = 0, want_h = 0;
        double want_hz = 0;

        if (!strcmp(argv[1], "set")) {
            if (sscanf(argv[2], "%dx%d@%lf", &want_w, &want_h, &want_hz) != 3) {
                fprintf(stderr, "bad mode: %s (want WxH@HZ)\n", argv[2]);
                return 2;
            }
        } else {
            /* best FPS：保持当前分辨率，挑最接近片源帧率整数倍的刷新率 */
            memset(&cur, 0, sizeof(cur));
            cur.crtc_id = crtc_id;
            if (xioctl(fd, DRM_IOCTL_MODE_GETCRTC, &cur) < 0) {
                perror("getcrtc");
                return 1;
            }
            want_w = cur.mode.hdisplay;
            want_h = cur.mode.vdisplay;
            double fps = atof(argv[2]);
            if (fps <= 0) return 2;
            /* 优先 1:1，其次整数倍（25->50），再否则保持原样 */
            double cands[3] = { fps, fps * 2, fps * 1001.0 / 1000.0 };
            want_hz = fps;
            for (int i = 0; i < 3; i++) {
                if (pick_mode(&conn, modes, want_w, want_h, cands[i], &want) == 0) {
                    want_hz = cands[i];
                    break;
                }
            }
            if (want_hz == fps && pick_mode(&conn, modes, want_w, want_h, want_hz, &want) < 0) {
                fprintf(stderr, "no %dx%d mode near %.2f/%.2f Hz\n",
                        want_w, want_h, fps, fps * 2);
                return 3;
            }
        }

        if (pick_mode(&conn, modes, want_w, want_h, want_hz, &want) < 0) {
            fprintf(stderr, "no %dx%d @ ~%.2f Hz\n", want_w, want_h, want_hz);
            return 3;
        }

        memset(&cur, 0, sizeof(cur));
        cur.crtc_id = crtc_id;
        xioctl(fd, DRM_IOCTL_MODE_GETCRTC, &cur);
        cur_fb = cur.fb_id;

        /* 上一次 set 没 restore 就再 set：先把旧的 dumb 归还，避免漏显存 */
        {
            uint32_t o_conn, o_crtc, o_fb, o_cfb, o_h;
            struct drm_mode_modeinfo o_m;
            if (load_state(&o_conn, &o_crtc, &o_fb, &o_m, &o_cfb, &o_h) == 0)
                destroy_dumb(fd, o_h);
        }

        if (cur.mode_valid)
            save_state(conn_id, crtc_id, cur_fb, &cur.mode, 0, 0);
        else
            fprintf(stderr, "warn: current crtc has no valid mode, state not saved\n");

        new_fb = make_fb(fd, want.hdisplay, want.vdisplay, &new_handle);
        if (!new_fb) {
            perror("make_fb");
            return 1;
        }
        if (do_setcrtc(fd, crtc_id, new_fb, conn_id, &want) < 0) {
            perror("setcrtc");
            destroy_dumb(fd, new_handle);
            return 1;
        }
        if (cur.mode_valid)
            save_state(conn_id, crtc_id, cur_fb, &cur.mode, new_fb, new_handle);
        printf("set: %s %u Hz fb=%u (was fb=%u)\n", want.name, want.vrefresh, new_fb, cur_fb);
        return 0;
    }

    fprintf(stderr, "unknown command %s\n", argv[1]);
    return 2;
}