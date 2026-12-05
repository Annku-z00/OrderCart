/*
 * KeyMaker.c - Meesho Guard licence key generator (native Win32)
 * =============================================================
 *
 * A single-window tool the seller runs to mint one licence key for one PC and
 * publish it in the same click.  It replaces the Python/Tkinter KeyMaker with a
 * tiny native exe that needs no Python install, no console and no extra DLLs
 * beyond what every Windows box already has.
 *
 * What it owns
 * ------------
 *   * the whole UI (native controls, SysDateTimePick32 calendar, presets)
 *   * the DPAPI-encrypted config (Gist id + PAT) in config.dat
 *   * WinHTTP: read the seller's **secret Gist** for the live licence list and
 *     PATCH it back when a key is published (see msguard/gist.py)
 *   * the clipboard
 *
 * What it does NOT own
 * --------------------
 *   The RSA-2048 signature.  A second signer in C would have to reproduce
 *   msguard's byte-exact scheme (PKCS#1 v1.5 + SHA-256 over a *canonical*
 *   json.dumps, sorted keys, no spaces).  One stray byte would make every key
 *   this tool mints unverifiable in OrderCart - a silent, expensive failure.
 *   So signing is delegated to admin_keymaker/sign_cli.py (the authoritative
 *   signer) and this program only moves JSON around it.
 *
 *   That keeps the security model intact: the private key is never in this
 *   binary and is never parsed by it.
 *
 * Look and feel
 * -------------
 *   Everything is drawn by this file - there is no theme engine behind it:
 *     * owner-drawn buttons (g_btn_kinds -> WM_DRAWITEM) with hover, pressed
 *       and focus states;
 *     * the date picker is subclassed and painted dark, because
 *       SysDateTimePick32 has no dark variant and renders as a white block;
 *     * field borders, section rules and the header are painted by the window
 *       behind its children (WM_PAINT + the g_rings list);
 *     * the saved licences are an owner-drawn list so a row can carry four
 *       columns and a status colour.
 *   Sizes are authored at 96 DPI and passed through S(): the process claims
 *   DPI awareness at startup, so a 125 % display gets a bigger window with
 *   crisp text instead of a bitmap-stretched one.
 *
 * Build:  see build_keymaker_c.bat  (gcc -mwindows -O2 -s)
 */

#define WIN32_LEAN_AND_MEAN
#define UNICODE
#define _UNICODE
#define _WIN32_WINNT 0x0601

#include <windows.h>
#include <commctrl.h>
#include <winhttp.h>
#include <wincrypt.h>
#include <shellapi.h>
#include <shlwapi.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

/* ------------------------------------------------------------------------- */
/* Tunables                                                                   */
/* ------------------------------------------------------------------------- */
#define APP_TITLE       L"KeyMaker - Meesho Guard"
#define WINDOW_W        620
#define WINDOW_H        776
#define CONFIG_FILE     L"config.dat"
#define LICENSES_FILE   L"licenses.json"
/* Plain keys beside the exe (never published); the signer owns this file. */
#define KEYS_FILE       L"keys.local.json"
#define MAX_FIELD       512
#define MAX_URL         1024

/*
 * The online licence database is one **secret Gist** (the same one
 * OrderCart's licence core reads - msguard/gist.py).  Only the id is public;
 * the PAT that may write it lives encrypted in config.dat.
 */
#define DEFAULT_GIST_ID L"a80ca055e78d08bac743be575472aa5b"
#define GIST_HOST       L"api.github.com"
#define GIST_FILE       L"gistfile1.txt"
#define GIST_FILE_OLD   L"licenses.json"

/* ------------------------------------------------------------------------- */
/* Palette + metrics.  Same values as ui/style.css, so KeyMaker and the        */
/* customer's OrderCart window read as one product.                           */
/* ------------------------------------------------------------------------- */
#define C_PAGE       RGB(0x0E, 0x10, 0x13)   /* window background            */
#define C_INPUT      RGB(0x20, 0x24, 0x2C)   /* text fields                  */
#define C_INPUT_HI   RGB(0x0A, 0x0C, 0x0F)   /* the key box (deeper inset)   */
#define C_GHOST      RGB(0x26, 0x2B, 0x34)   /* secondary button             */
#define C_GHOST_HI   RGB(0x2E, 0x34, 0x3E)
#define C_BLUE       RGB(0x3B, 0x82, 0xF6)   /* the primary action           */
#define C_BLUE_HI    RGB(0x2F, 0x6F, 0xD8)
#define C_HAIR       RGB(0x2A, 0x2F, 0x38)
#define C_HAIR_SOFT  RGB(0x1F, 0x23, 0x2A)
#define C_INK        RGB(0xE7, 0xEA, 0xF0)
#define C_INK2       RGB(0xBD, 0xC4, 0xCE)
#define C_MUT        RGB(0x8A, 0x92, 0xA0)
#define C_FAINT      RGB(0x5C, 0x62, 0x70)
#define C_OK         RGB(0x3F, 0xB9, 0x50)
#define C_WARN       RGB(0xD2, 0x99, 0x22)
#define C_BAD        RGB(0xF8, 0x51, 0x49)

#define C_EDGE       RGB(0x45, 0x4C, 0x59)   /* field border (3:1 on the page) */

#define PAD          20
#define CONTENT      (WINDOW_W - PAD * 2)

/*
 * The layout is authored in 96-DPI pixels and multiplied by the screen's own
 * scale.  The window declares itself DPI-aware (KeyMaker.manifest), so this is
 * what keeps the text sharp at 125 % / 150 % instead of letting Windows
 * bitmap-stretch the whole window.
 */
static int g_dpi = 96;
#define S(v)         MulDiv((v), g_dpi, 96)

/* Control ids */
#define IDC_GIT           1001
#define IDC_NAME          1002
#define IDC_PCID          1003
#define IDC_PASTE         1004
#define IDC_DATE          1005
#define IDC_ONEMONTH      1006
#define IDC_THREEMONTH    1007
#define IDC_ONEYEAR       1008
#define IDC_LIFETIME      1009
#define IDC_GO            1010
#define IDC_KEYBOX        1011
#define IDC_STATUS        1012
#define IDC_REVOKE_EDIT   1013
#define IDC_REVOKE        1014
#define IDC_DELETE        1015
#define IDC_PUBLISH       1016
#define IDC_SYNC          1017
#define IDC_ROWS          1018

/* How an owner-drawn button is painted. */
enum { BTN_GHOST = 0, BTN_PRIMARY, BTN_OUTLINE, BTN_DANGER };

static const struct { int id; int kind; } g_btn_kinds[] = {
    { IDC_GIT,        BTN_GHOST   },
    { IDC_PASTE,      BTN_GHOST   },
    { IDC_ONEMONTH,   BTN_GHOST   },
    { IDC_THREEMONTH, BTN_GHOST   },
    { IDC_ONEYEAR,    BTN_GHOST   },
    { IDC_LIFETIME,   BTN_GHOST   },
    { IDC_GO,         BTN_PRIMARY },
    { IDC_SYNC,       BTN_GHOST   },
    { IDC_REVOKE,     BTN_GHOST   },
    { IDC_DELETE,     BTN_DANGER  },
    { IDC_PUBLISH,    BTN_OUTLINE }
};
/* Git settings dialog */
#define IDC_DLG_REPO      1100
#define IDC_DLG_TOKEN     1101
#define IDC_DLG_SAVE      1102
#define IDC_DLG_CANCEL    1103
#define IDC_DLG_ACCOUNTS  1104
#define IDC_DLG_ADD       1105
#define IDC_DLG_REMOVE    1106
#define IDC_DLG_USE       1107

/* ------------------------------------------------------------------------- */
static WCHAR g_gist[MAX_FIELD];
static WCHAR g_token[MAX_FIELD * 2];

/* Saved Git accounts: several Gist ids / tokens, pick one at a time          */
/* ------------------------------------------------------------------------- */

#define MAX_ACCOUNTS 8

typedef struct {
    WCHAR label[64];        /* the Gist id - what the combo shows */
    WCHAR gist[MAX_FIELD];
    WCHAR token[MAX_FIELD * 2];
} GitAccount;

static GitAccount g_accounts[MAX_ACCOUNTS];
static int g_account_count;
static int g_account_active = -1;   /* index in g_accounts, -1 = none */
static int g_dlg_pick = -1;        /* account highlighted in the settings dialog */
static void reload_account_combo(HWND dlg);

/* Point the live g_gist / g_token at a saved account. */
static void account_apply(int index)
{
    if (index < 0 || index >= g_account_count) return;
    wcsncpy(g_gist, g_accounts[index].gist, MAX_FIELD - 1);
    g_gist[MAX_FIELD - 1] = 0;
    wcsncpy(g_token, g_accounts[index].token, MAX_FIELD * 2 - 1);
    g_token[MAX_FIELD * 2 - 1] = 0;
    g_account_active = index;
}

/* Remember the live repo/token as an account (add or update, by repo). */
static int account_remember(const WCHAR *repo, const WCHAR *token)
{
    int i;
    if (!repo || !repo[0]) return -1;
    for (i = 0; i < g_account_count; i++) {
        if (_wcsicmp(g_accounts[i].gist, repo) == 0) {
            wcsncpy(g_accounts[i].token, token, MAX_FIELD * 2 - 1);
            g_accounts[i].token[MAX_FIELD * 2 - 1] = 0;
            g_account_active = i;
            return i;
        }
    }
    if (g_account_count >= MAX_ACCOUNTS) return -1;
    i = g_account_count++;
    wcsncpy(g_accounts[i].gist, repo, MAX_FIELD - 1);
    g_accounts[i].gist[MAX_FIELD - 1] = 0;
    wcsncpy(g_accounts[i].label, repo, 63);
    g_accounts[i].label[63] = 0;
    wcsncpy(g_accounts[i].token, token, MAX_FIELD * 2 - 1);
    g_accounts[i].token[MAX_FIELD * 2 - 1] = 0;
    g_account_active = i;
    return i;
}

static int account_find(const WCHAR *repo)
{
    int i;
    if (!repo || !repo[0]) return -1;
    for (i = 0; i < g_account_count; i++) {
        if (_wcsicmp(g_accounts[i].gist, repo) == 0) return i;
    }
    return -1;
}

static void account_remove(int index)
{
    int i;
    if (index < 0 || index >= g_account_count) return;
    for (i = index; i < g_account_count - 1; i++) g_accounts[i] = g_accounts[i + 1];
    g_account_count--;
    if (g_account_active == index) g_account_active = g_account_count ? 0 : -1;
    else if (g_account_active > index) g_account_active--;
    if (g_account_active >= 0) account_apply(g_account_active);
    else { g_gist[0] = 0; g_token[0] = 0; }
}

/* ------------------------------------------------------------------------- */
/* Small helpers                                                              */
/* ------------------------------------------------------------------------- */
static HINSTANCE g_inst;
static HWND g_main, g_status, g_keybox, g_name, g_pcid, g_date, g_revoke;
static HWND g_combo;
/* Index of the saved row loaded into the form, or -1 for a fresh mint. */
static int g_loaded_row = -1;

/* ---- Saved-licence rows: filled by sync_from_git / parse_rows ---- */
#define MAX_ROWS 512

typedef struct {
    WCHAR customer[MAX_FIELD];
    WCHAR key_hash[MAX_FIELD];
    WCHAR key_hint[MAX_FIELD];
    WCHAR pc_id[MAX_FIELD];
    WCHAR expiry[64];
    WCHAR status[32];
} LedgerRowView;

static LedgerRowView g_rows[MAX_ROWS];
static int g_row_count;
/* Parallel to g_rows: the plain key, when the local staging list knows it. */
static WCHAR g_row_plain[MAX_ROWS][64];

static HFONT g_font, g_font_bold, g_font_mono;
static HFONT g_font_small, g_font_title, g_font_eyebrow, g_font_key;
static HBRUSH g_bg, g_brush_input, g_brush_key;
static HWND g_pc_hint;                       /* the PC ID verdict line      */
static HWND g_gist_label;                    /* footer: which Gist is live  */
static COLORREF g_status_color = C_INK2;
static COLORREF g_pc_hint_color = C_FAINT;

/* 1-px outlines the window paints behind its child controls, so the fields
   look like fields without the light WS_EX_CLIENTEDGE bevel. */
#define MAX_RINGS 12
static RECT g_rings[MAX_RINGS];
static int  g_ring_radius[MAX_RINGS];
static int  g_ring_count;

/* Config (repo + token), loaded once at start. */

static void status_set(const WCHAR *text, COLORREF color);

/* Date-picker preset tag (defined with the picker, below).  Row load needs it
   to keep a "lifetime" row's preset in step with the date it shows. */
static void choose_preset(int months, const WCHAR *tag);

/* UTF-8 <-> wide.  The signer speaks UTF-8; the UI speaks UTF-16. */
static WCHAR *utf8_to_wide(const char *src)
{
    int need;
    WCHAR *out;
    if (!src) return NULL;
    need = MultiByteToWideChar(CP_UTF8, 0, src, -1, NULL, 0);
    if (need <= 0) return NULL;
    out = (WCHAR *)calloc((size_t)need + 1, sizeof(WCHAR));
    if (!out) return NULL;
    MultiByteToWideChar(CP_UTF8, 0, src, -1, out, need);
    return out;
}

static char *wide_to_utf8(const WCHAR *src)
{
    int need;
    char *out;
    if (!src) return NULL;
    need = WideCharToMultiByte(CP_UTF8, 0, src, -1, NULL, 0, NULL, NULL);
    if (need <= 0) return NULL;
    out = (char *)calloc((size_t)need + 1, 1);
    if (!out) return NULL;
    WideCharToMultiByte(CP_UTF8, 0, src, -1, out, need, NULL, NULL);
    return out;
}

static WCHAR *read_control(int id)
{
    HWND h = GetDlgItem(g_main, id);
    int len;
    WCHAR *buf;
    if (!h) return NULL;
    len = GetWindowTextLengthW(h);
    buf = (WCHAR *)calloc((size_t)len + 2, sizeof(WCHAR));
    if (!buf) return NULL;
    GetWindowTextW(h, buf, len + 1);
    return buf;
}

/* Strip spaces/dashes and upper-case - the id the customer pasted. */
static void clean_pc_id(WCHAR *text)
{
    WCHAR *r = text, *w = text;
    if (!text) return;
    for (; *r; r++) {
        if (*r == L' ' || *r == L'-' || *r == L'\t') continue;
        *w++ = (WCHAR)towupper(*r);
    }
    *w = 0;
}

static BOOL dir_of_self(WCHAR *out, DWORD count)
{
    DWORD n = GetModuleFileNameW(NULL, out, count);
    WCHAR *slash;
    if (n == 0 || n >= count) return FALSE;
    slash = wcsrchr(out, L'\\');
    if (!slash) return FALSE;
    *slash = 0;
    return TRUE;
}

static void path_beside_self(const WCHAR *leaf, WCHAR *out, DWORD count)
{
    WCHAR dir[MAX_PATH];
    if (!dir_of_self(dir, MAX_PATH)) {
        wcsncpy(out, leaf, count - 1);
        out[count - 1] = 0;
        return;
    }
    _snwprintf(out, count - 1, L"%s\\%s", dir, leaf);
    out[count - 1] = 0;
}

/* ------------------------------------------------------------------------- */
/* Config: DPAPI-encrypted config.dat                                         */
/* ------------------------------------------------------------------------- */
/*
 * The file holds one line per value, DPAPI-scopeprotected to this Windows user:
 *
 *     repo\n<blob-of-token>
 *
 * A stolen config.dat is useless on another machine or another account, so the
 * PAT never sits in plain text on disk.
 */
static BOOL dpapi_encrypt(const WCHAR *plain, BYTE **out, DWORD *out_len)
{
    DATA_BLOB in, ent;
    char *utf8;
    if (!plain || !out || !out_len) return FALSE;
    utf8 = wide_to_utf8(plain);
    if (!utf8) return FALSE;
    in.pbData = (BYTE *)utf8;
    in.cbData = (DWORD)strlen(utf8);
    if (!CryptProtectData(&in, L"KeyMaker token", NULL, NULL, NULL,
                          CRYPTPROTECT_UI_FORBIDDEN, &ent)) {
        free(utf8);
        return FALSE;
    }
    free(utf8);
    *out = (BYTE *)malloc(ent.cbData);
    if (!*out) {
        LocalFree(ent.pbData);
        return FALSE;
    }
    memcpy(*out, ent.pbData, ent.cbData);
    *out_len = ent.cbData;
    LocalFree(ent.pbData);
    return TRUE;
}

static WCHAR *dpapi_decrypt(const BYTE *blob, DWORD blob_len)
{
    DATA_BLOB in, out;
    WCHAR *wide = NULL;
    char *utf8;
    if (!blob || !blob_len) return NULL;
    in.pbData = (BYTE *)blob;
    in.cbData = blob_len;
    if (!CryptUnprotectData(&in, NULL, NULL, NULL, NULL,
                            CRYPTPROTECT_UI_FORBIDDEN, &out))
        return NULL;
    utf8 = (char *)calloc(out.cbData + 1, 1);
    if (utf8) {
        memcpy(utf8, out.pbData, out.cbData);
        wide = utf8_to_wide(utf8);
        free(utf8);
    }
    LocalFree(out.pbData);
    return wide;
}

static void config_load(void)
{
    WCHAR path[MAX_PATH];
    HANDLE f;
    DWORD size, got = 0;
    BYTE *data;

    g_gist[0] = 0;
    g_token[0] = 0;
    g_account_count = 0;
    g_account_active = -1;
    /* The Gist is fixed for this product, so it is the default even on a first
       run: the seller only has to paste the token. */
    wcsncpy(g_gist, DEFAULT_GIST_ID, MAX_FIELD - 1);
    g_gist[MAX_FIELD - 1] = 0;

    path_beside_self(CONFIG_FILE, path, MAX_PATH);
    f = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, NULL,
                    OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (f == INVALID_HANDLE_VALUE) return;
    size = GetFileSize(f, NULL);
    if (size < 8 || size > 128 * 1024) { CloseHandle(f); return; }
    data = (BYTE *)malloc(size);
    if (!data) { CloseHandle(f); return; }
    if (!ReadFile(f, data, size, &got, NULL) || got != size) {
        free(data); CloseHandle(f); return;
    }
    CloseHandle(f);

    {
        DWORD magic = 0;
        memcpy(&magic, data, sizeof(DWORD));
        if (magic == 0x3247434FU) {
            DWORD count = 0, pos = sizeof(DWORD);
            DWORD active = 0xFFFFFFFFu;
            memcpy(&count, data + pos, sizeof(DWORD)); pos += sizeof(DWORD);
            if (count > MAX_ACCOUNTS) count = MAX_ACCOUNTS;
            while (count-- > 0 && pos + sizeof(DWORD) <= size) {
                DWORD r_len = 0, t_len = 0;
                char *r8;
                WCHAR *rw;
                memcpy(&r_len, data + pos, sizeof(DWORD)); pos += sizeof(DWORD);
                if (r_len > MAX_FIELD * 4 || pos + r_len > size) break;
                r8 = (char *)calloc(r_len + 1, 1);
                if (!r8) break;
                memcpy(r8, data + pos, r_len); pos += r_len;
                rw = utf8_to_wide(r8);
                free(r8);
                if (pos + sizeof(DWORD) > size) { free(rw); break; }
                memcpy(&t_len, data + pos, sizeof(DWORD)); pos += sizeof(DWORD);
                if (pos + t_len > size) { free(rw); break; }
                if (rw && rw[0] && g_account_count < MAX_ACCOUNTS) {
                    int i = g_account_count;
                    WCHAR *tok = dpapi_decrypt(data + pos, t_len);
                    wcsncpy(g_accounts[i].gist, rw, MAX_FIELD - 1);
                    g_accounts[i].gist[MAX_FIELD - 1] = 0;
                    wcsncpy(g_accounts[i].label, rw, 63);
                    g_accounts[i].label[63] = 0;
                    g_accounts[i].token[0] = 0;
                    if (tok) {
                        wcsncpy(g_accounts[i].token, tok, MAX_FIELD * 2 - 1);
                        g_accounts[i].token[MAX_FIELD * 2 - 1] = 0;
                        free(tok);
                    }
                    g_account_count++;
                }
                free(rw);
                pos += t_len;
            }
            if (pos + sizeof(DWORD) <= size) {
                memcpy(&active, data + pos, sizeof(DWORD));
            }
            if (active < (DWORD)g_account_count) account_apply((int)active);
            else if (g_account_count > 0) account_apply(0);
            free(data);
            return;
        }
    }

    /* v1: <repo_len><repo bytes><DPAPI token blob> */
    {
        DWORD repo_bytes = 0;
        BYTE *cursor;
        WCHAR repo[MAX_FIELD];
        repo[0] = 0;
        memcpy(&repo_bytes, data, sizeof(DWORD));
        if (repo_bytes >= MAX_FIELD * 4 || 4 + repo_bytes > size) {
            free(data);
            return;
        }
        cursor = data + 4;
        if (repo_bytes > 0) {
            char *tmp = (char *)calloc(repo_bytes + 1, 1);
            if (tmp) {
                WCHAR *wide;
                memcpy(tmp, cursor, repo_bytes);
                wide = utf8_to_wide(tmp);
                if (wide) {
                    wcsncpy(repo, wide, MAX_FIELD - 1);
                    repo[MAX_FIELD - 1] = 0;
                    free(wide);
                }
                free(tmp);
            }
        }
        cursor += repo_bytes;
        {
            DWORD token_len = size - 4 - repo_bytes;
            if (token_len > 0) {
                WCHAR *tok = dpapi_decrypt(cursor, token_len);
                if (tok) {
                    wcsncpy(g_token, tok, MAX_FIELD * 2 - 1);
                    g_token[MAX_FIELD * 2 - 1] = 0;
                    free(tok);
                }
            }
        }
        wcsncpy(g_gist, repo, MAX_FIELD - 1);
        g_gist[MAX_FIELD - 1] = 0;
        if (g_gist[0]) account_remember(g_gist, g_token);
    }
    free(data);
}

static BOOL config_save(void)
{
    WCHAR path[MAX_PATH];
    HANDLE f;
    DWORD wrote = 0;
    DWORD total;
    BYTE *buffer;

    /* Layout v2 (all saved accounts live in one DPAPI-protected blob):
         DWORD magic 'OCG2'
         DWORD count
         then per account: DWORD repo_len, repo bytes, DWORD token_len,
                           DPAPI token bytes
       v1 files (a bare repo + token) are still read by config_load. */
    {
        DWORD magic = 0x3247434FU;      /* "OCG2" */
        DWORD count = (DWORD)g_account_count;
        DWORD i, size = sizeof(DWORD) * 2;

        for (i = 0; i < count; i++) {
            size += sizeof(DWORD) * 2 + (DWORD)wcslen(g_accounts[i].gist) * 4 + 4096;
        }
        buffer = (BYTE *)malloc(size);
        if (!buffer) return FALSE;
        total = 0;
        memcpy(buffer + total, &magic, sizeof(DWORD)); total += sizeof(DWORD);
        memcpy(buffer + total, &count, sizeof(DWORD)); total += sizeof(DWORD);
        for (i = 0; i < count; i++) {
            char *r8 = wide_to_utf8(g_accounts[i].gist);
            BYTE *tb = NULL;
            DWORD tb_len = 0, r_len = r8 ? (DWORD)strlen(r8) : 0;
            if (r8 && dpapi_encrypt(g_accounts[i].token, &tb, &tb_len)) {
                memcpy(buffer + total, &r_len, sizeof(DWORD)); total += sizeof(DWORD);
                memcpy(buffer + total, r8, r_len); total += r_len;
                memcpy(buffer + total, &tb_len, sizeof(DWORD)); total += sizeof(DWORD);
                memcpy(buffer + total, tb, tb_len); total += tb_len;
                free(tb);
            }
            free(r8);
        }
        {
            DWORD active = (DWORD)(g_account_active < 0 ? 0xFFFFFFFFu
                                                        : (DWORD)g_account_active);
            BYTE *grown = (BYTE *)realloc(buffer, total + sizeof(DWORD));
            if (grown) buffer = grown;
            memcpy(buffer + total, &active, sizeof(DWORD)); total += sizeof(DWORD);
        }
    }

    path_beside_self(CONFIG_FILE, path, MAX_PATH);
    f = CreateFileW(path, GENERIC_WRITE, 0, NULL, CREATE_ALWAYS,
                    FILE_ATTRIBUTE_NORMAL, NULL);
    if (f == INVALID_HANDLE_VALUE) {
        free(buffer);
        return FALSE;
    }
    WriteFile(f, buffer, total, &wrote, NULL);
    CloseHandle(f);
    free(buffer);
    return wrote == total;
}

/* ------------------------------------------------------------------------- */
/* JSON: a minimal reader for the few fields we exchange                      */
/* ------------------------------------------------------------------------- */
/*
 * Both ends of this pipe are ours (sign_cli.py writes, we read), and the only
 * GitHub payload we parse is {"sha": "..."} / {"files":{"…":{"content":"…"}}}.
 * A full parser would be dead weight, so this finds a top-level "key": "value"
 * and unescapes it.
 *
 * The unescaper must mirror json_escape_utf8() (and GitHub's own encoder)
 * exactly: a body we escape as \u000a has to come back as one newline, not as
 * the six characters "u000a" - otherwise a published ledger could not be read
 * back and every key would look wrong to the seller.
 */
static int hex_val(WCHAR c)
{
    if (c >= L'0' && c <= L'9') return (int)(c - L'0');
    if (c >= L'a' && c <= L'f') return (int)(c - L'a') + 10;
    if (c >= L'A' && c <= L'F') return (int)(c - L'A') + 10;
    return -1;
}

/* Parse the four hex digits of a \uXXXX escape; -1 when they are not hex. */
static int hex4(const WCHAR *p)
{
    int i, value = 0, digit;
    for (i = 0; i < 4; i++) {
        digit = hex_val(p[i]);
        if (digit < 0) return -1;
        value = value * 16 + digit;
    }
    return value;
}

static WCHAR *json_get_string(const WCHAR *json, const WCHAR *key)
{
    WCHAR pattern[128];
    const WCHAR *p;
    WCHAR *out;
    size_t n = 0;
    if (!json || !key) return NULL;
    _snwprintf(pattern, 127, L"\"%s\"", key);
    pattern[127] = 0;
    p = wcsstr(json, pattern);
    if (!p) return NULL;
    p += wcslen(pattern);
    while (*p == L' ' || *p == L'\t' || *p == L':' || *p == L'\n' || *p == L'\r') p++;
    if (*p != L'"') return NULL;
    p++;
    out = (WCHAR *)calloc(wcslen(p) + 2, sizeof(WCHAR));
    if (!out) return NULL;
    while (*p && *p != L'"') {
        if (*p == (WCHAR)0x5C && p[1]) {
            p++;
            switch (*p) {
            case L'n': out[n++] = L'\n'; break;
            case L't': out[n++] = L'\t'; break;
            case L'r': out[n++] = L'\r'; break;
            case L'"': out[n++] = L'"'; break;
            case (WCHAR)0x5C: out[n++] = (WCHAR)0x5C; break;
            case L'/': out[n++] = L'/'; break;
            case L'u':
                /* \uXXXX - the form both our escaper and GitHub use for
                 * control bytes.  A surrogate pair arrives as two escapes and
                 * becomes two UTF-16 units, which is what a WCHAR string
                 * wants; a malformed escape is copied as written. */
                {
                    int value = hex4(p + 1);
                    if (value >= 0) {
                        out[n++] = (WCHAR)value;
                        p += 4;
                    } else {
                        out[n++] = *p;
                    }
                }
                break;
            default: out[n++] = *p; break;
            }
            p++;
            continue;
        }
        out[n++] = *p++;
    }
    out[n] = 0;
    return out;
}

/*
 * A number field as text: `"revoked": 3` -> L"3".
 *
 * json_get_string() only reads quoted values, and the signer reports the
 * Revoke / Delete counters as bare numbers.  The key is searched from the
 * front, which is safe for both answers: each puts its count *before* the
 * `document` string (a copy of the whole ledger, where the same word also
 * appears, escaped).
 */
static WCHAR *json_get_number(const WCHAR *json, const WCHAR *key)
{
    WCHAR pattern[128];
    const WCHAR *p;
    WCHAR *out;
    size_t n = 0;

    if (!json || !key) return NULL;
    _snwprintf(pattern, 127, L"\"%s\"", key);
    pattern[127] = 0;
    p = wcsstr(json, pattern);
    if (!p) return NULL;
    p += wcslen(pattern);
    while (*p == L' ' || *p == L'\t' || *p == L':' || *p == L'\n' || *p == L'\r') p++;
    if (*p == L'"') p++;                    /* a quoted number reads the same */
    if (*p < L'0' || *p > L'9') return NULL;
    while (p[n] >= L'0' && p[n] <= L'9') n++;
    out = (WCHAR *)calloc(n + 1, sizeof(WCHAR));
    if (!out) return NULL;
    memcpy(out, p, n * sizeof(WCHAR));
    out[n] = 0;
    return out;
}

/* Escape a wide string into a JSON string literal (UTF-8 body). */
static char *json_escape_utf8(const WCHAR *text)
{
    char *utf8 = wide_to_utf8(text ? text : L"");
    char *out;
    size_t i, n = 0;
    if (!utf8) return NULL;
    out = (char *)calloc(strlen(utf8) * 6 + 8, 1);
    if (!out) {
        free(utf8);
        return NULL;
    }
    for (i = 0; utf8[i]; i++) {
        unsigned char c = (unsigned char)utf8[i];
        if (c == (char)34 || c == (char)92) {
            out[n++] = (char)92;
            out[n++] = (char)c;
        } else if (c < 0x20) {
            n += (size_t)sprintf(out + n, "\\u%04x", c);
        } else {
            out[n++] = (char)c;
        }
    }
    out[n] = 0;
    free(utf8);
    return out;
}

/* ------------------------------------------------------------------------- */
/* Running the signer (python sign_cli.py generate <json>)                    */
/* ------------------------------------------------------------------------- */
/*
 * The request goes on the command line (short, no quoting pitfalls beyond what
 * is built here) and the answer comes back on the signer's stdout.
 */
/* The signer's stderr, kept so a failure can be shown verbatim. */
static char *g_signer_stderr = NULL;

static void signer_stderr_free(void)
{
    free(g_signer_stderr);
    g_signer_stderr = NULL;
}

/* Read one pipe to the end. */
static char *drain(HANDLE h)
{
    size_t cap = 4096, total = 0;
    char *buf = (char *)calloc(cap, 1);
    if (!buf) return NULL;
    for (;;) {
        DWORD got = 0;
        if (total + 4096 + 1 > cap) {
            char *bigger;
            cap *= 2;
            bigger = (char *)realloc(buf, cap);
            if (!bigger) break;
            buf = bigger;
        }
        if (!ReadFile(h, buf + total, 4096, &got, NULL) || got == 0) break;
        total += got;
        buf[total] = 0;
    }
    return buf;
}

/*
 * Run the signer.  The request travels as a **temp file**, not on the command
 * line: a JSON blob full of quotes and backslashes passed through CreateProcess
 * argv quoting is exactly the kind of thing that breaks one Windows update
 * later.  stdout and stderr are captured separately, so a real error message
 * reaches the status line instead of "no key/document returned".
 */
static char *run_signer(const char *mode, const char *json)
{
    SECURITY_ATTRIBUTES sa;
    HANDLE out_rd = NULL, out_wr = NULL, err_rd = NULL, err_wr = NULL;
    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    WCHAR exe_dir[MAX_PATH], script[MAX_PATH], req[MAX_PATH], cmdline[MAX_FIELD * 4];
    FILE *f;
    int attempt;
    const WCHAR *interpreters[] = { L"py -3.12", L"py", L"python", L"python3" };
    char *answer = NULL;

    signer_stderr_free();
    if (!dir_of_self(exe_dir, MAX_PATH)) return NULL;
    _snwprintf(script, MAX_PATH - 1, L"%s\\sign_cli.py", exe_dir);
    script[MAX_PATH - 1] = 0;
    _snwprintf(req, MAX_PATH - 1, L"%s\\_request.tmp", exe_dir);
    req[MAX_PATH - 1] = 0;

    /* Write the request as UTF-8. */
    {
        char *req8 = wide_to_utf8(req);
        if (!req8) return NULL;
        f = fopen(req8, "wb");
        free(req8);
        if (!f) return NULL;
        fwrite(json, 1, strlen(json), f);
        fclose(f);
    }

    sa.nLength = sizeof(sa);
    sa.bInheritHandle = TRUE;
    sa.lpSecurityDescriptor = NULL;
    if (!CreatePipe(&out_rd, &out_wr, &sa, 0) ||
        !CreatePipe(&err_rd, &err_wr, &sa, 0)) {
        CloseHandle(out_rd); CloseHandle(out_wr);
        CloseHandle(err_rd); CloseHandle(err_wr);
        DeleteFileW(req);
        return NULL;
    }
    SetHandleInformation(out_rd, HANDLE_FLAG_INHERIT, 0);
    SetHandleInformation(err_rd, HANDLE_FLAG_INHERIT, 0);

    for (attempt = 0; attempt < 4; attempt++) {
        WCHAR *mode_w = utf8_to_wide(mode);
        if (!mode_w) break;
        _snwprintf(cmdline, MAX_FIELD * 4 - 1,
                   L"%s \"%s\" %s \"%s\"",
                   interpreters[attempt], script, mode_w, req);
        cmdline[MAX_FIELD * 4 - 1] = 0;
        free(mode_w);

        ZeroMemory(&si, sizeof(si));
        si.cb = sizeof(si);
        si.dwFlags = STARTF_USESTDHANDLES;
        si.hStdOutput = out_wr;
        si.hStdError = err_wr;
        si.hStdInput = NULL;
        ZeroMemory(&pi, sizeof(pi));

        if (CreateProcessW(NULL, cmdline, NULL, NULL, TRUE, CREATE_NO_WINDOW,
                           NULL, exe_dir, &si, &pi)) {
            CloseHandle(pi.hThread);
            CloseHandle(out_wr);
            CloseHandle(err_wr);
            answer = drain(out_rd);
            g_signer_stderr = drain(err_rd);
            CloseHandle(out_rd);
            CloseHandle(err_rd);
            WaitForSingleObject(pi.hProcess, 60000);
            CloseHandle(pi.hProcess);
            break;
        }
        /* This interpreter is not on PATH - try the next one. */
        CloseHandle(out_wr);
        CloseHandle(err_wr);
        CloseHandle(out_rd);
        CloseHandle(err_rd);
        answer = NULL;
        /* Reopen the pipes for the next attempt. */
        if (!CreatePipe(&out_rd, &out_wr, &sa, 0) ||
            !CreatePipe(&err_rd, &err_wr, &sa, 0)) {
            DeleteFileW(req);
            return NULL;
        }
        SetHandleInformation(out_rd, HANDLE_FLAG_INHERIT, 0);
        SetHandleInformation(err_rd, HANDLE_FLAG_INHERIT, 0);
    }

    DeleteFileW(req);
    return answer;
}


/* ------------------------------------------------------------------------- */
/* WinHTTP helpers                                                            */
/* ------------------------------------------------------------------------- */
/* One request; returns the body (caller frees) and the status in *status. */
static char *http_request(const WCHAR *host, const WCHAR *path,
                          const WCHAR *verb, const WCHAR *token,
                          const char *body, DWORD *status, DWORD *out_len)
{
    HINTERNET session = NULL, connect = NULL, request = NULL;
    WCHAR headers[1024];
    char *buffer = NULL;
    DWORD total = 0, got = 0, code = 0, code_size = sizeof(code);
    size_t cap = 8192;

    *status = 0;
    if (out_len) *out_len = 0;

    session = WinHttpOpen(L"KeyMaker/1.0", WINHTTP_ACCESS_TYPE_DEFAULT_PROXY,
                          WINHTTP_NO_PROXY_NAME, WINHTTP_NO_PROXY_BYPASS, 0);
    if (!session) return NULL;
    WinHttpSetTimeouts(session, 8000, 8000, 12000, 20000);

    connect = WinHttpConnect(session, host, INTERNET_DEFAULT_HTTPS_PORT, 0);
    if (!connect) goto done;

    request = WinHttpOpenRequest(connect, verb, path, NULL, WINHTTP_NO_REFERER,
                                 WINHTTP_DEFAULT_ACCEPT_TYPES,
                                 WINHTTP_FLAG_SECURE);
    if (!request) goto done;

    _snwprintf(headers, 1023,
               L"Accept: application/vnd.github+json\r\n"
               L"User-Agent: OrderCartKeyMaker\r\n"
               L"Cache-Control: no-cache\r\n"
               L"X-GitHub-Api-Version: 2022-11-28\r\n"
               L"%s"          /* a PATCH must declare its body as JSON */
               L"%s%s%s",
               body ? L"Content-Type: application/json\r\n" : L"",
               token && token[0] ? L"Authorization: Bearer " : L"",
               token && token[0] ? token : L"",
               token && token[0] ? L"\r\n" : L"");
    headers[1023] = 0;

    if (!WinHttpSendRequest(request, headers, (DWORD)-1L,
                            (LPVOID)body, body ? (DWORD)strlen(body) : 0,
                            body ? (DWORD)strlen(body) : 0, 0))
        goto done;
    if (!WinHttpReceiveResponse(request, NULL)) goto done;

    WinHttpQueryHeaders(request,
                        WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER,
                        WINHTTP_HEADER_NAME_BY_INDEX, &code, &code_size,
                        WINHTTP_NO_HEADER_INDEX);
    *status = code;

    buffer = (char *)calloc(cap, 1);
    if (!buffer) goto done;
    for (;;) {
        got = 0;
        if (!WinHttpReadData(request, buffer + total, 4096, &got) || got == 0)
            break;
        total += got;
        if (total + 4096 + 1 > cap) {
            char *bigger;
            cap *= 2;
            bigger = (char *)realloc(buffer, cap);
            if (!bigger) break;
            buffer = bigger;
        }
        buffer[total] = 0;
    }
    if (out_len) *out_len = total;

done:
    if (request) WinHttpCloseHandle(request);
    if (connect) WinHttpCloseHandle(connect);
    if (session) WinHttpCloseHandle(session);
    return buffer;
}

/* The Gist API keeps the file content inline, so no base64 helpers are needed. */


/* ------------------------------------------------------------------------- */
/* Gist: read the live licence list and PATCH it back                         */
/* ------------------------------------------------------------------------- */

/*
 * Read the live ledger out of the Gist.  Returns the text (caller frees) or
 * NULL with *status set: 404 means "no Gist / no such file", which the caller
 * reports as "nothing published yet" rather than as an error.
 *
 * A Gist answer carries every file inline:
 *     {"files":{"gistfile1.txt":{"content":"{...}"},"licenses.json":{...}}}
 * so the content is already a plain (un-escaped) string - no base64, which the
 * contents API needed and a Gist does not.
 */
static char *gist_read_text(DWORD *status)
{
    WCHAR path[MAX_URL];
    const WCHAR *pick[2];
    char *body, *text;
    WCHAR *wide, *content = NULL;
    DWORD len = 0;
    int i;

    _snwprintf(path, MAX_URL - 1, L"/gists/%s",
               g_gist[0] ? g_gist : DEFAULT_GIST_ID);
    path[MAX_URL - 1] = 0;

    body = http_request(GIST_HOST, path, L"GET", g_token, NULL, status, &len);
    if (!body) return NULL;
    if (*status != 200) {
        free(body);
        return NULL;
    }
    wide = utf8_to_wide(body);
    free(body);
    if (!wide) return NULL;

    /* Prefer gistfile1.txt; a Gist still carrying the old name works too. */
    pick[0] = GIST_FILE;
    pick[1] = GIST_FILE_OLD;
    for (i = 0; i < 2 && !content; i++) {
        WCHAR *at = wcsstr(wide, pick[i]);
        if (!at) continue;
        content = json_get_string(at, L"content");
    }
    if (!content) content = json_get_string(wide, L"content");
    free(wide);
    if (!content) return NULL;
    if (!content[0]) {              /* empty file: nothing published yet */
        free(content);
        return NULL;
    }
    text = wide_to_utf8(content);
    free(content);
    return text;
}

/*
 * Build the PATCH body for a ledger text (caller frees):
 *
 *     {"files":{"gistfile1.txt":{"content":"<escaped ledger JSON>"}}}
 *
 * Kept separate from the HTTP call so tools/keymaker_selftest.c can prove the
 * escaping and the shape without a network or a GitHub token - a stray quote
 * here would corrupt the published ledger and every key with it.
 */
static char *build_publish_body(const char *text)
{
    char *escaped, *body;

    if (!text || !text[0]) return NULL;
    {
        WCHAR *wide = utf8_to_wide(text);
        if (!wide) return NULL;
        escaped = json_escape_utf8(wide);
        free(wide);
    }
    if (!escaped) return NULL;

    body = (char *)calloc(strlen(escaped) + 128, 1);
    if (!body) {
        free(escaped);
        return NULL;
    }
    /* The file name is a constant, so no escaping (and no %s) is needed. */
    sprintf(body, "{\"files\":{\"" "gistfile1.txt" "\":{\"content\":\"%s\"}}}",
            escaped);
    free(escaped);
    return body;
}

/*
 * Publish the staged ledger: one PATCH to the Gist, in exactly the shape the
 * online licence database expects (see build_publish_body above).
 *
 * *status gets the HTTP code (200 on success, 401/404/422 otherwise) so the
 * status line can name the real reason instead of "publish failed".
 */
static BOOL gist_write_text(const char *text, DWORD *status)
{
    WCHAR path[MAX_URL];
    char *body;
    BOOL ok = FALSE;

    body = build_publish_body(text);
    if (!body) return FALSE;

    _snwprintf(path, MAX_URL - 1, L"/gists/%s",
               g_gist[0] ? g_gist : DEFAULT_GIST_ID);
    path[MAX_URL - 1] = 0;
    {
        char *answer = http_request(GIST_HOST, path, L"PATCH", g_token, body,
                                    status, NULL);
        ok = (*status == 200);
        if (answer) free(answer);
    }
    free(body);
    return ok;
}


/* Copy text to the Windows clipboard (the key is what the seller sends). */
static void clipboard_set(const WCHAR *text)
{
    HGLOBAL mem;
    size_t bytes;
    if (!text) return;
    bytes = (wcslen(text) + 1) * sizeof(WCHAR);
    mem = GlobalAlloc(GMEM_MOVEABLE, bytes);
    if (!mem) return;
    memcpy(GlobalLock(mem), text, bytes);
    GlobalUnlock(mem);
    if (OpenClipboard(g_main)) {
        EmptyClipboard();
        SetClipboardData(CF_UNICODETEXT, mem);
        CloseClipboard();
    } else {
        GlobalFree(mem);
    }
}

/* ------------------------------------------------------------------------- */
/* Git settings dialog                                                        */
/* ------------------------------------------------------------------------- */
static INT_PTR CALLBACK git_dlg_proc(HWND dlg, UINT msg, WPARAM wp, LPARAM lp)
{
    (void)lp;
    switch (msg) {
    case WM_INITDIALOG:
        SetWindowTextW(dlg, L"Git settings");
        /* Pre-filled with the seller's Gist, so a first run only has to paste
           the token (github_pat_… or ghp_…). */
        SetDlgItemTextW(dlg, IDC_DLG_REPO, g_gist[0] ? g_gist : DEFAULT_GIST_ID);
        SetDlgItemTextW(dlg, IDC_DLG_TOKEN, g_token);
        g_dlg_pick = g_account_active;
        reload_account_combo(dlg);
        /* The template carries no DS_SETFONT, so every control starts with the
           stock system font; hand them the window's Segoe UI so the dialog
           does not look like it came from another program. */
        {
            HWND child = GetWindow(dlg, GW_CHILD);
            while (child) {
                SendMessageW(child, WM_SETFONT, (WPARAM)g_font, TRUE);
                child = GetWindow(child, GW_HWNDNEXT);
            }
        }
        return TRUE;
    case WM_CTLCOLORDLG:
    case WM_CTLCOLORSTATIC:
        SetBkColor((HDC)wp, RGB(0x0E, 0x10, 0x13));
        SetTextColor((HDC)wp, RGB(0xE7, 0xEA, 0xF0));
        return (INT_PTR)g_bg;
    case WM_CTLCOLORBTN:
        SetBkColor((HDC)wp, RGB(0x0E, 0x10, 0x13));
        return (INT_PTR)g_bg;
    case WM_COMMAND:
        switch (LOWORD(wp)) {
        case IDC_DLG_ACCOUNTS:
            if (HIWORD(wp) == CBN_SELCHANGE) {
                int sel = (int)SendDlgItemMessageW(dlg, IDC_DLG_ACCOUNTS,
                                                   CB_GETCURSEL, 0, 0);
                if (sel >= 0 && sel < g_account_count) {
                    /* Show that account's repo + token so it can be edited. */
                    SetDlgItemTextW(dlg, IDC_DLG_REPO, g_accounts[sel].gist);
                    SetDlgItemTextW(dlg, IDC_DLG_TOKEN, g_accounts[sel].token);
                    g_dlg_pick = sel;
                }
            }
            return TRUE;
        case IDC_DLG_ADD:
            /* An empty form is how "add another account" starts. */
            SetDlgItemTextW(dlg, IDC_DLG_REPO, L"");
            SetDlgItemTextW(dlg, IDC_DLG_TOKEN, L"");
            g_dlg_pick = -1;
            SetFocus(GetDlgItem(dlg, IDC_DLG_REPO));
            return TRUE;
        case IDC_DLG_REMOVE: {
            int sel = g_dlg_pick;
            if (sel < 0) {
                sel = (int)SendDlgItemMessageW(dlg, IDC_DLG_ACCOUNTS,
                                               CB_GETCURSEL, 0, 0);
            }
            if (sel >= 0 && sel < g_account_count) {
                account_remove(sel);
                reload_account_combo(dlg);
                g_dlg_pick = g_account_active;
            }
            return TRUE;
        }
        case IDC_DLG_USE: {
            /* Make the selected account the live one and close. */
            WCHAR repo[MAX_FIELD], token[MAX_FIELD * 2];
            int sel = g_dlg_pick;
            if (sel < 0) {
                sel = (int)SendDlgItemMessageW(dlg, IDC_DLG_ACCOUNTS,
                                               CB_GETCURSEL, 0, 0);
            }
            GetDlgItemTextW(dlg, IDC_DLG_REPO, repo, MAX_FIELD);
            GetDlgItemTextW(dlg, IDC_DLG_TOKEN, token, MAX_FIELD * 2);
            if (!repo[0]) {
                MessageBoxW(dlg, L"Enter the Gist ID first.", APP_TITLE,
                            MB_ICONINFORMATION);
                return TRUE;
            }
            account_remember(repo, token);
            account_apply(account_find(repo));
            config_save();
            EndDialog(dlg, 1);
            return TRUE;
        }
        case IDC_DLG_SAVE:
            GetDlgItemTextW(dlg, IDC_DLG_REPO, g_gist, MAX_FIELD);
            GetDlgItemTextW(dlg, IDC_DLG_TOKEN, g_token, MAX_FIELD * 2);
            account_remember(g_gist, g_token);
            if (g_gist[0]) account_apply(account_find(g_gist));
            if (!config_save()) {
                MessageBoxW(dlg, L"config.dat could not be written next to the exe.",
                            APP_TITLE, MB_ICONERROR);
                return TRUE;
            }
            EndDialog(dlg, 1);
            return TRUE;
        case IDC_DLG_CANCEL:
        case IDCANCEL:
            EndDialog(dlg, 0);
            return TRUE;
        }
        break;
    }
    return FALSE;
}

/*
 * A hand-built dialog template: a 320x162 box with the account picker, the
 * Gist id and token edits, and the Save / Use & Sync / Cancel row.
 * Built in code so there is no .rc file to compile or ship.
 *
 * Two rules decide whether DialogBoxIndirectParamW can read it at all, and
 * this builder got both of them wrong - which is why the Git Settings button
 * did nothing at all:
 *
 *   1. The menu and class arrays are each ONE null WORD when absent.  The old
 *      code wrote two WORDs for every array, shifting the title and every item
 *      two bytes: Windows read an empty title and then parsed the item list
 *      from the wrong offset.
 *   2. Every DLGITEMTEMPLATE must start on a DWORD boundary.  The items are
 *      variable-length (their class and text strings), so the padding has to
 *      be added per item - see ADD_ITEM below.
 *
 * The strides are the on-the-wire 18 bytes, not sizeof(DLGTEMPLATE) /
 * sizeof(DLGITEMTEMPLATE): MSVC pads both to 20 and that alone silently breaks
 * the template (MinGW happens to pack them to 18).
 */

/* Refill the account drop-down in the settings dialog. */
static void reload_account_combo(HWND dlg)
{
    HWND combo = GetDlgItem(dlg, IDC_DLG_ACCOUNTS);
    int i;
    if (!combo) return;
    SendMessageW(combo, CB_RESETCONTENT, 0, 0);
    if (g_account_count == 0) {
        SendMessageW(combo, CB_ADDSTRING, 0, (LPARAM)L"(no saved account yet)");
        SendMessageW(combo, CB_SETCURSEL, 0, 0);
        g_dlg_pick = -1;
        return;
    }
    for (i = 0; i < g_account_count; i++) {
        WCHAR line[128 + MAX_FIELD];
        _snwprintf(line, 128 + MAX_FIELD - 1, L"%s%s", g_accounts[i].gist,
                   g_accounts[i].token[0] ? L"" : L"   (no token)");
        line[128 + MAX_FIELD - 1] = 0;
        SendMessageW(combo, CB_ADDSTRING, 0, (LPARAM)line);
    }
    if (g_dlg_pick < 0 || g_dlg_pick >= g_account_count) g_dlg_pick = 0;
    SendMessageW(combo, CB_SETCURSEL, (WPARAM)g_dlg_pick, 0);
}

static BOOL show_git_settings(HWND owner)
{
    HGLOBAL mem;
    LPDLGTEMPLATE tpl;
    LPDLGITEMTEMPLATE item;
    LPWORD p;
    WCHAR *w;
    int saved;
    const int TEMPLATE_BYTES = 8192;

    mem = GlobalAlloc(GPTR, TEMPLATE_BYTES);
    if (!mem) return FALSE;
    /* The template must stay locked until the dialog has been created; the
       old code unlocked (and could move) the block before passing it. */
    tpl = (LPDLGTEMPLATE)GlobalLock(mem);
    if (!tpl) { GlobalFree(mem); return FALSE; }
    memset(tpl, 0, TEMPLATE_BYTES);

    tpl->style = DS_MODALFRAME | DS_CENTER | WS_POPUP | WS_CAPTION | WS_SYSMENU;
    tpl->dwExtendedStyle = 0;
    tpl->cdit = 12;
    tpl->x = 0; tpl->y = 0; tpl->cx = 320; tpl->cy = 162;

    /* 18 bytes is the on-the-wire size of this header, whatever sizeof() says. */
    p = (LPWORD)((BYTE *)tpl + 18);
    *p++ = 0;                               /* no menu: one null WORD */
    *p++ = 0;                               /* no class: one null WORD */

    w = (WCHAR *)p;
    wcscpy(w, L"Git settings");
    p = (LPWORD)(w + wcslen(w) + 1);

    #define ADD_ITEM(class_, text_, id_, style_, x_, y_, cx_, cy_)            \
        do {                                                                  \
            while (((ULONG_PTR)p) & 3) *p++ = 0;      /* DWORD boundary */    \
            item = (LPDLGITEMTEMPLATE)p;                                      \
            item->style = (style_);                                           \
            item->dwExtendedStyle = 0;                                        \
            item->x = (short)(x_); item->y = (short)(y_);                     \
            item->cx = (short)(cx_); item->cy = (short)(cy_);                 \
            item->id = (WORD)(id_);                                           \
            p = (LPWORD)((BYTE *)item + 18);   /* 18 wire bytes per item */   \
            w = (WCHAR *)p;                                                   \
            wcscpy(w, (class_)); p = (LPWORD)(w + wcslen(w) + 1);             \
            w = (WCHAR *)p;                                                   \
            wcscpy(w, (text_)); p = (LPWORD)(w + wcslen(w) + 1);              \
            *p++ = 0;                          /* no creation data */         \
        } while (0)

    ADD_ITEM(L"STATIC", L"Licence Gist:", (WORD)-1,
             WS_CHILD | WS_VISIBLE, 10, 8, 100, 10);
    ADD_ITEM(L"COMBOBOX", L"", IDC_DLG_ACCOUNTS,
             WS_CHILD | WS_VISIBLE | WS_TABSTOP | WS_VSCROLL | CBS_DROPDOWNLIST,
             10, 19, 224, 120);
    ADD_ITEM(L"BUTTON", L"New", IDC_DLG_ADD,
             WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON, 240, 19, 34, 13);
    ADD_ITEM(L"BUTTON", L"Remove", IDC_DLG_REMOVE,
             WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON, 277, 19, 44, 13);

    ADD_ITEM(L"STATIC", L"Gist ID (the licence database):", (WORD)-1,
             WS_CHILD | WS_VISIBLE, 10, 42, 220, 10);
    ADD_ITEM(L"EDIT", L"", IDC_DLG_REPO,
             WS_CHILD | WS_VISIBLE | WS_BORDER | WS_TABSTOP | ES_AUTOHSCROLL,
             10, 53, 311, 14);

    ADD_ITEM(L"STATIC", L"GitHub token (PAT with the 'gist' scope):",
             (WORD)-1, WS_CHILD | WS_VISIBLE, 10, 75, 300, 10);
    ADD_ITEM(L"EDIT", L"", IDC_DLG_TOKEN,
             WS_CHILD | WS_VISIBLE | WS_BORDER | WS_TABSTOP | ES_PASSWORD |
             ES_AUTOHSCROLL, 10, 86, 311, 14);

    ADD_ITEM(L"STATIC", L"Saved encrypted on this PC (DPAPI). Used on start-up.",
             (WORD)-1, WS_CHILD | WS_VISIBLE, 10, 108, 300, 10);

    ADD_ITEM(L"BUTTON", L"Save", IDC_DLG_SAVE,
             WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_DEFPUSHBUTTON,
             175, 132, 60, 18);
    ADD_ITEM(L"BUTTON", L"Use && Sync", IDC_DLG_USE,
             WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON,
             240, 132, 82, 18);
    ADD_ITEM(L"BUTTON", L"Cancel", IDC_DLG_CANCEL,
             WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON,
             80, 132, 60, 18);

    #undef ADD_ITEM

    saved = (int)DialogBoxIndirectParamW(g_inst, tpl, owner, git_dlg_proc, 0);
    GlobalUnlock(mem);
    GlobalFree(mem);
    /* -1 (the modal loop could not even create the dialog) used to be read as
       "saved": the window vanished again and a surprise sync ran instead. */
    if (saved == -1) {
        status_set(L"Git settings could not be opened.", RGB(0xF8, 0x71, 0x71));
        MessageBoxW(owner, L"The Git settings window could not be created.",
                    APP_TITLE, MB_ICONERROR);
        return FALSE;
    }
    if (saved) status_set(L"Git settings saved.", RGB(0x34, 0xD3, 0x99));
    return saved ? TRUE : FALSE;
}

/* ------------------------------------------------------------------------- */
/* Status line                                                                */
/* ------------------------------------------------------------------------- */
/* Which Gist is live, in the footer where it is read once and then ignored -
   the caption is for the product name. */
static void show_gist_in_footer(void)
{
    WCHAR t[128];
    if (!g_gist_label) return;
    if (!g_gist[0]) {
        SetWindowTextW(g_gist_label, L"no Gist set - Git settings");
        return;
    }
    {
        size_t n = wcslen(g_gist);
        if (n > 20)
            _snwprintf(t, 127, L"gist %.8s...%.8s", g_gist, g_gist + (n - 8));
        else
            _snwprintf(t, 127, L"gist %s", g_gist);
    }
    t[127] = 0;
    SetWindowTextW(g_gist_label, t);
}

static void status_set(const WCHAR *text, COLORREF color)
{
    if (!g_status) return;
    g_status_color = color;
    SetWindowTextW(g_status, text ? text : L"");
    InvalidateRect(g_status, NULL, TRUE);
    UpdateWindow(g_status);
}

/*
 * The PC ID is the one field where a typo is silent and expensive: the key
 * mints fine and then refuses to unlock the customer's PC.  So the field says
 * out loud whether what is typed can be a PC ID at all, before Generate.
 */
static void pc_validate(void)
{
    WCHAR raw[80];
    WCHAR hex[40];
    WCHAR msg[160];
    int i, n = 0, bad = 0;

    if (!g_pc_hint) return;
    GetWindowTextW(g_pcid, raw, 80);

    for (i = 0; raw[i]; i++) {
        WCHAR c = raw[i];
        if (c == L' ' || c == L'-' || c == L'_' || c == L'.') continue;
        if (n == 0 && (c == L'O' || c == L'o')) continue;      /* the OC- prefix */
        if (n == 0 && (c == L'C' || c == L'c')) continue;
        if ((c >= L'0' && c <= L'9') || (c >= L'A' && c <= L'F') || (c >= L'a' && c <= L'f')) {
            if (n < 39) hex[n] = (c >= L'a' && c <= L'f') ? (WCHAR)(c - 32) : c;
            n++;
        } else {
            bad = 1;
        }
    }
    hex[n > 39 ? 39 : n] = 0;

    if (n == 0 && !bad) {
        g_pc_hint_color = C_FAINT;
        SetWindowTextW(g_pc_hint, L"12 hex digits - the OC- code under Settings > Licence.");
    } else if (bad) {
        g_pc_hint_color = C_BAD;
        SetWindowTextW(g_pc_hint, L"That is not a PC ID - hex digits only, e.g. OC-AEBD-46E3-644C.");
    } else if (n == 12 || n == 16) {
        int k = 0, j;
        msg[k++] = L'O'; msg[k++] = L'C'; msg[k++] = L'-';
        for (j = 0; j < n; j += 4) {
            if (j) msg[k++] = L'-';
            msg[k++] = hex[j]; msg[k++] = hex[j + 1];
            msg[k++] = hex[j + 2]; msg[k++] = hex[j + 3];
        }
        msg[k] = 0;
        g_pc_hint_color = C_OK;
        _snwprintf(raw, 79, L"%s  -  this key will refuse every other PC", msg);
        SetWindowTextW(g_pc_hint, raw);
    } else if (n < 12) {
        g_pc_hint_color = C_WARN;
        _snwprintf(msg, 159, L"%d of 12 hex digits - %d more to go.", n, 12 - n);
        SetWindowTextW(g_pc_hint, msg);
    } else {
        g_pc_hint_color = C_BAD;
        _snwprintf(msg, 159, L"%d hex digits - a PC ID is 12 (16 on older installs).", n);
        SetWindowTextW(g_pc_hint, msg);
    }
    InvalidateRect(g_pc_hint, NULL, TRUE);
}

/* Show why the signer said no: its own stderr when it wrote one, a fallback
   otherwise.  "no key/document returned" helped nobody. */
static void show_signer_failure(const WCHAR *fallback)
{
    WCHAR message[1024];
    if (g_signer_stderr && g_signer_stderr[0]) {
        WCHAR *detail = utf8_to_wide(g_signer_stderr);
        if (detail) {
            _snwprintf(message, 1023, L"Signer: %s", detail);
            message[1023] = 0;
            free(detail);
            status_set(message, RGB(0xF8, 0x71, 0x71));
            return;
        }
    }
    status_set(fallback, RGB(0xF8, 0x71, 0x71));
}

/* ------------------------------------------------------------------------- */
/* The one big action: generate -> sign -> copy -> push                       */
/* ------------------------------------------------------------------------- */
static void on_generate(void)
{
    WCHAR *name, *pcid, path[MAX_PATH];
    SYSTEMTIME st;
    char *request_json = NULL, *signer_out;
    WCHAR *answer = NULL, *key = NULL, *doc = NULL, *err = NULL;

    name = read_control(IDC_NAME);
    pcid = read_control(IDC_PCID);
    if (!name || !name[0]) {
        status_set(L"Enter the customer name first.", RGB(0xF8, 0x71, 0x71));
        free(name); free(pcid);
        return;
    }
    if (!pcid || !pcid[0]) {
        status_set(L"Paste the PC ID (OC-XXXX-XXXX-XXXX).", RGB(0xF8, 0x71, 0x71));
        free(name); free(pcid);
        return;
    }
    clean_pc_id(pcid);

    SendMessageW(g_date, DTM_GETSYSTEMTIME, 0, (LPARAM)&st);
    path_beside_self(LICENSES_FILE, path, MAX_PATH);
    {
        /* The path is a Windows path full of backslashes; inside a JSON
           string every one must be doubled, or the signer's json.loads dies
           on "Invalid \escape" (C:\Users -> \U). */
        char *local8 = json_escape_utf8(path);
        const WCHAR *preset = (const WCHAR *)GetWindowLongPtrW(g_date, GWLP_USERDATA);
        char *nm8 = json_escape_utf8(name);
        char *pc8 = json_escape_utf8(pcid);
        const char *preset8 = "none";
        if (preset && wcscmp(preset, L"lifetime") == 0) preset8 = "lifetime";
        else if (preset && wcscmp(preset, L"1month") == 0) preset8 = "1month";
        else if (preset && wcscmp(preset, L"3months") == 0) preset8 = "3months";
        else if (preset && wcscmp(preset, L"1year") == 0) preset8 = "1year";

        /* Editing a saved record (a customer who formatted their PC) must
           update that row in place - never append a second one for the same
           person.  The signer matches it by customer name. */
        const char *rebind8 = "";
        if (g_loaded_row >= 0 && g_loaded_row < g_row_count) {
            const WCHAR *row_pc = g_rows[g_loaded_row].pc_id;
            const WCHAR *row_name = g_rows[g_loaded_row].customer;
            if (row_pc[0] && wcscmp(row_pc, pcid) != 0) {
                rebind8 = ",\"rebind\":true";
            } else if (row_name[0] && wcscmp(row_name, name) == 0) {
                rebind8 = ",\"rebind\":true";
            }
        }
        request_json = (char *)calloc(strlen(local8 ? local8 : "") * 2 +
                                      (nm8 ? strlen(nm8) : 0) * 2 +
                                      (pc8 ? strlen(pc8) : 0) * 2 + 512, 1);
        if (request_json) {
            sprintf(request_json,
                    "{\"customer\":\"%s\",\"pc_id\":\"%s\",\"preset\":\"%s\","
                    "\"expiry\":\"%04d-%02d-%02d\",\"path\":\"%s\"%s}",
                    nm8 ? nm8 : "", pc8 ? pc8 : "", preset8,
                    st.wYear, st.wMonth, st.wDay, local8 ? local8 : "", rebind8);
        }
        free(local8); free(nm8); free(pc8);
    }
    free(name);
    free(pcid);

    if (!request_json) {
        status_set(L"Out of memory.", RGB(0xF8, 0x71, 0x71));
        return;
    }
    status_set(L"Signing...", RGB(0xE7, 0xEA, 0xF0));
    SetCursor(LoadCursorW(NULL, IDC_WAIT));
    signer_out = run_signer("generate", request_json);
    free(request_json);
    SetCursor(LoadCursorW(NULL, IDC_ARROW));

    if (!signer_out || !signer_out[0]) {
        free(signer_out);
        show_signer_failure(
            L"Signer failed - check that Python is installed and sign_cli.py "
            L"sits next to KeyMaker.exe.");
        return;
    }
    answer = utf8_to_wide(signer_out);
    free(signer_out);
    if (!answer) {
        status_set(L"The signer returned unreadable text.", RGB(0xF8, 0x71, 0x71));
        return;
    }
    key = json_get_string(answer, L"key");
    doc = json_get_string(answer, L"document");
    err = json_get_string(answer, L"error");
    free(answer);

    if (!key || !doc) {
        free(key); free(doc); free(err);
        show_signer_failure(L"The signer returned no key.");
        return;
    }
    free(err);

    SetWindowTextW(g_keybox, key);
    clipboard_set(key);
    /* The key is staged locally and copied, but NOT published: it only works
       once the seller presses "Git Push / Publish" and the client can see it
       in the live ledger. */
    if (g_revoke) SetWindowTextW(g_revoke, key);
    status_set(L"Key copied. Press Git Push to publish it.",
               RGB(0xF5, 0xB5, 0x4B));
    free(doc);
    free(key);
}

/* ------------------------------------------------------------------------- */
/* Revoke: mark matching rows revoked and push                                */
/* ------------------------------------------------------------------------- */

/* Read `licenses.json` from beside the exe.  Returns the bytes (caller frees)
   or NULL when the file is missing / empty - "nothing staged yet". */
static char *read_local_ledger(void)
{
    WCHAR path[MAX_PATH];
    char *text = NULL, *p8;
    HANDLE f;
    DWORD len = 0;

    path_beside_self(LICENSES_FILE, path, MAX_PATH);
    p8 = wide_to_utf8(path);
    if (!p8) return NULL;
    f = fopen(p8, "rb");
    free(p8);
    if (!f) return NULL;
    fseek(f, 0, SEEK_END);
    len = ftell(f);
    fseek(f, 0, SEEK_SET);
    text = (char *)calloc((size_t)len + 1, 1);
    if (text && len) fread(text, 1, len, f);
    fclose(f);
    if (text && !text[0]) {
        free(text);
        text = NULL;
    }
    return text;
}

/*
 * Auto-publish after Revoke / Delete.
 *
 * A revoke (or a delete) that only lives in this folder is invisible to the
 * customer's app, which keeps working until the seller remembers to press
 * "Git Push / Publish".  The change is therefore uploaded in the same click;
 * verb is "Revoked" / "Removed" and count_s the signer's counter (may be NULL).
 * No token, no internet: the local change stands and the status line says what
 * is missing, so the old manual path still works.
 */
static void auto_publish(const WCHAR *verb, const WCHAR *count_s)
{
    WCHAR message[384];
    char *local_text;
    DWORD http_status = 0;

    if (!g_token[0]) {
        _snwprintf(message, 383,
                   L"%s %s licence(s) locally - add a GitHub token in Git "
                   L"Settings, then press Git Push to make it live.",
                   verb, count_s && count_s[0] ? count_s : L"1");
        message[383] = 0;
        status_set(message, RGB(0xF5, 0xB5, 0x4B));
        return;
    }

    local_text = read_local_ledger();
    if (!local_text) {
        status_set(L"The local licence list could not be read - the change is "
                   L"NOT live online. Press Git Push to retry.",
                   RGB(0xF8, 0x71, 0x71));
        return;
    }

    status_set(L"Publishing the new licence list...", RGB(0xE7, 0xEA, 0xF0));
    SetCursor(LoadCursorW(NULL, IDC_WAIT));
    {
        BOOL pushed = gist_write_text(local_text, &http_status);
        SetCursor(LoadCursorW(NULL, IDC_ARROW));
        if (pushed) {
            _snwprintf(message, 383,
                       L"\u2705 %s - the list is live online, so that PC "
                       L"refuses on its next check.", verb);
            message[383] = 0;
            status_set(message, RGB(0x34, 0xD3, 0x99));
        } else if (http_status == 401 || http_status == 403) {
            _snwprintf(message, 383,
                       L"\u26A0 %s locally, but the publish was refused "
                       L"(HTTP %lu) - the token needs the 'gist' scope. "
                       L"Press Git Push to retry.",
                       verb, (unsigned long)http_status);
            message[383] = 0;
            status_set(message, RGB(0xF8, 0x71, 0x71));
        } else {
            _snwprintf(message, 383,
                       L"\u26A0 %s locally, but the Gist did not answer "
                       L"(HTTP %lu). Press Git Push to retry.",
                       verb, (unsigned long)http_status);
            message[383] = 0;
            status_set(message, RGB(0xF8, 0x71, 0x71));
        }
    }
    free(local_text);
}

static void on_revoke(void)
{
    WCHAR *needle, path[MAX_PATH];
    char *request_json, *out;
    WCHAR *answer, *doc, *err, *revoked_s;

    needle = read_control(IDC_REVOKE_EDIT);
    if (!needle || !needle[0]) {
        status_set(L"Paste a key or type the customer name to revoke.",
                   RGB(0xF8, 0x71, 0x71));
        free(needle);
        return;
    }
    path_beside_self(LICENSES_FILE, path, MAX_PATH);
    {
        char *n8 = json_escape_utf8(needle);
        char *p8 = json_escape_utf8(path);   /* backslashes, same as above */
        request_json = (char *)calloc(strlen(n8 ? n8 : "") * 2 +
                                      strlen(p8 ? p8 : "") * 2 + 256, 1);
        if (request_json) {
            sprintf(request_json, "{\"match\":\"%s\",\"path\":\"%s\"}",
                    n8 ? n8 : "", p8 ? p8 : "");
        }
        free(n8);
        free(p8);
    }
    free(needle);
    if (!request_json) return;

    status_set(L"Revoking...", RGB(0xE7, 0xEA, 0xF0));
    SetCursor(LoadCursorW(NULL, IDC_WAIT));
    out = run_signer("revoke", request_json);
    free(request_json);
    SetCursor(LoadCursorW(NULL, IDC_ARROW));

    if (!out || !out[0]) {
        free(out);
        show_signer_failure(L"Revoke failed - the signer did not answer.");
        return;
    }
    answer = utf8_to_wide(out);
    free(out);
    if (!answer) return;
    doc = json_get_string(answer, L"document");
    err = json_get_string(answer, L"error");
    revoked_s = json_get_number(answer, L"revoked");
    free(answer);

    if (!doc) {
        free(err);
        free(revoked_s);
        show_signer_failure(L"Nothing was revoked - no matching licence.");
        return;
    }
    free(err);
    free(doc);
    /* Published in the same click: a revoke that stayed local would leave the
       customer's app working until the seller remembered to press Git Push. */
    auto_publish(L"Revoked", revoked_s);
    free(revoked_s);
}

/* A row was picked: fill the form so it can be rebinded or acted on. */
static void on_row_selected(void)
{
    int sel = (int)SendMessageW(g_combo, LB_GETCURSEL, 0, 0);
    WCHAR *pcid;

    if (sel < 0 || sel >= g_row_count) return;
    g_loaded_row = sel;

    SetWindowTextW(g_name, g_rows[sel].customer);
    SetWindowTextW(g_pcid, g_rows[sel].pc_id);
    if (g_row_plain[sel][0]) {
        SetWindowTextW(g_keybox, g_row_plain[sel]);
        SetWindowTextW(g_revoke, g_row_plain[sel]);
    } else {
        /* The published ledger never carries the plain key; show the hint so
           it is obvious which row is loaded, and let the target box use the
           customer name so Revoke / Delete still match the record. */
        SetWindowTextW(g_keybox, g_rows[sel].key_hint);
        SetWindowTextW(g_revoke, g_rows[sel].customer[0] ? g_rows[sel].customer
                                                         : g_rows[sel].key_hint);
    }
    if (g_date) {
        /* dd-MM-yyyy -> SYSTEMTIME, so the picker shows the saved expiry. */
        WCHAR yy[8] = L"", mm[8] = L"", dd[8] = L"";
        if (swscanf(g_rows[sel].expiry, L"%4[0-9]-%2[0-9]-%2[0-9]", yy, mm, dd) == 3) {
            SYSTEMTIME st;
            GetLocalTime(&st);
            st.wYear = (WORD)_wtoi(yy);
            st.wMonth = (WORD)_wtoi(mm);
            st.wDay = (WORD)_wtoi(dd);
            DateTime_SetSystemtime(g_date, GDT_VALID, &st);
        }
        /* A "lifetime" row is stored as the word, not a date, so the picker
           above never parsed it: give it the far-future date *and* the tag, or
           the next Generate would send preset:"none" for a never-expires key.
           Any dated row must not inherit the preset clicked before it (Lifetime
           would turn a saved 1-month row into 2099-12-31). */
        if (wcscmp(g_rows[sel].expiry, L"lifetime") == 0)
            choose_preset(0, L"lifetime");
        else
            SetWindowLongPtrW(g_date, GWLP_USERDATA, 0);
    }
    (void)pcid;
    status_set(L"Loaded - paste a new PC ID and press Generate to rebind.",
               RGB(0x3B, 0x82, 0xF6));
}

/* Delete: remove the record from the local list entirely (no push). */
static void on_delete(void)
{
    WCHAR *needle, path[MAX_PATH];
    char *request_json, *out;
    WCHAR *answer, *doc, *err, *removed_s;

    needle = read_control(IDC_REVOKE_EDIT);
    if (!needle || !needle[0]) {
        status_set(L"Paste a key or type the customer name to delete.",
                   RGB(0xF8, 0x71, 0x71));
        free(needle);
        return;
    }
    path_beside_self(LICENSES_FILE, path, MAX_PATH);
    {
        char *n8 = json_escape_utf8(needle);
        char *p8 = json_escape_utf8(path);
        request_json = (char *)calloc(strlen(n8 ? n8 : "") * 2 +
                                      strlen(p8 ? p8 : "") * 2 + 256, 1);
        if (request_json) {
            sprintf(request_json, "{\"match\":\"%s\",\"path\":\"%s\"}",
                    n8 ? n8 : "", p8 ? p8 : "");
        }
        free(n8);
        free(p8);
    }
    free(needle);
    if (!request_json) return;

    status_set(L"Deleting...", RGB(0xE7, 0xEA, 0xF0));
    SetCursor(LoadCursorW(NULL, IDC_WAIT));
    out = run_signer("delete", request_json);
    free(request_json);
    SetCursor(LoadCursorW(NULL, IDC_ARROW));

    if (!out || !out[0]) {
        free(out);
        show_signer_failure(L"Delete failed - the signer did not answer.");
        return;
    }
    answer = utf8_to_wide(out);
    free(out);
    if (!answer) return;
    doc = json_get_string(answer, L"document");
    err = json_get_string(answer, L"error");
    removed_s = json_get_number(answer, L"removed");
    free(answer);

    if (!doc) {
        free(err);
        free(removed_s);
        show_signer_failure(L"Nothing was deleted - no matching licence.");
        return;
    }
    free(err);
    free(doc);
    /* The removal is published in the same click - a line deleted only here
       would still let that PC in on its next check. */
    auto_publish(L"Removed", removed_s);
    free(removed_s);
}

/* Publish: PATCH the staged local list into the Gist.  Nothing is signed here
   - the local file is already signed by the signer; this only uploads it, and
   the customer app sees the new bytes on its very next check. */
static void on_publish(void)
{
    char *local_text;
    DWORD http_status = 0;

    if (!g_token[0]) {
        status_set(L"Add your GitHub token in Git Settings first.",
                   RGB(0xF8, 0x71, 0x71));
        return;
    }
    local_text = read_local_ledger();
    if (!local_text) {
        status_set(L"Nothing to publish - generate a key first.",
                   RGB(0xF8, 0x71, 0x71));
        return;
    }

    status_set(L"Publishing to the Gist...", RGB(0xE7, 0xEA, 0xF0));
    SetCursor(LoadCursorW(NULL, IDC_WAIT));
    {
        BOOL pushed = gist_write_text(local_text, &http_status);
        SetCursor(LoadCursorW(NULL, IDC_ARROW));
        if (pushed) {
            status_set(L"\u2705 Published to the Gist! Keys are live online.",
                       RGB(0x34, 0xD3, 0x99));
        } else if (http_status == 401 || http_status == 403) {
            status_set(L"Publish refused (HTTP 401/403) - the token needs the "
                       L"'gist' scope.", RGB(0xF8, 0x71, 0x71));
        } else if (http_status == 404) {
            status_set(L"Publish failed: the Gist ID in Git Settings was not "
                       L"found.", RGB(0xF8, 0x71, 0x71));
        } else {
            WCHAR message[512];
            _snwprintf(message, 511,
                       L"Publish failed (HTTP %lu). Check the Gist ID and token.",
                       (unsigned long)http_status);
            message[511] = 0;
            status_set(message, RGB(0xF8, 0x71, 0x71));
        }
    }
    free(local_text);
}

/* Convert exactly len UTF-8 bytes (the plain key is a known-length slice). */
static WCHAR *utf8_to_wide_len(const char *src, int len)
{
    WCHAR *out;
    int need;
    if (!src || len <= 0) return NULL;
    need = MultiByteToWideChar(CP_UTF8, 0, src, len, NULL, 0);
    if (need <= 0) return NULL;
    out = (WCHAR *)calloc((size_t)need + 1, sizeof(WCHAR));
    if (!out) return NULL;
    MultiByteToWideChar(CP_UTF8, 0, src, len, out, need);
    out[need] = 0;
    return out;
}

/* Whole-file write, UTF-8, no BOM - the ledger the client reads. */
static BOOL write_text_file(const WCHAR *path, const char *text)
{
    HANDLE h;
    DWORD written = 0, len;
    if (!path || !text) return FALSE;
    len = (DWORD)strlen(text);
    h = CreateFileW(path, GENERIC_WRITE, 0, NULL, CREATE_ALWAYS,
                    FILE_ATTRIBUTE_NORMAL, NULL);
    if (h == INVALID_HANDLE_VALUE) return FALSE;
    if (!WriteFile(h, text, len, &written, NULL) || written != len) {
        CloseHandle(h);
        return FALSE;
    }
    CloseHandle(h);
    return TRUE;
}

/* ------------------------------------------------------------------------- */
/* Saved licences: the live ledger, parsed into the drop-down                 */
/* ------------------------------------------------------------------------- */

/* Copy a JSON string value out of the single row object starting at p. */
static void row_field(const WCHAR *p, const WCHAR *key, WCHAR *out, DWORD count)
{
    WCHAR *v = json_get_string(p, key);
    out[0] = 0;
    if (!v) return;
    wcsncpy(out, v, count - 1);
    out[count - 1] = 0;
    free(v);
}

/* Find the ``rows`` array and walk its objects.  Returns how many were read. */
static int parse_rows(const char *text)
{
    WCHAR *wide, *rows, *p;
    int count = 0;

    g_row_count = 0;
    if (!text || !text[0]) return 0;
    wide = utf8_to_wide(text);
    if (!wide) return 0;

    rows = wcsstr(wide, L"\"rows\"");
    if (!rows) {
        free(wide);
        return 0;
    }
    p = wcschr(rows, L'[');
    if (!p) {
        free(wide);
        return 0;
    }

    while (*p && count < MAX_ROWS) {
        WCHAR *open_brace, *close_brace;
        WCHAR save;

        open_brace = wcschr(p, L'{');
        if (!open_brace) break;
        {
            int depth = 0;
            WCHAR *q = open_brace;
            close_brace = NULL;
            for (; *q; q++) {
                if (*q == L'{') depth++;
                else if (*q == L'}') {
                    depth--;
                    if (depth == 0) { close_brace = q; break; }
                }
            }
        }
        if (!close_brace) break;
        /* Isolate this object so a nested value cannot bleed into the next. */
        save = close_brace[1];
        close_brace[1] = 0;

        row_field(open_brace, L"customer", g_rows[count].customer, MAX_FIELD);
        row_field(open_brace, L"key_hash", g_rows[count].key_hash, MAX_FIELD);
        row_field(open_brace, L"key_hint", g_rows[count].key_hint, MAX_FIELD);
        row_field(open_brace, L"pc_id",    g_rows[count].pc_id,    MAX_FIELD);
        row_field(open_brace, L"expiry",   g_rows[count].expiry,   64);
        row_field(open_brace, L"status",   g_rows[count].status,   32);
        g_row_plain[count][0] = 0;

        close_brace[1] = save;
        p = close_brace + 1;
        count++;
    }
    g_row_count = count;
    free(wide);
    return count;
}

/* The local staging list knows plain keys the published ledger never carries.
   They live in ``keys.local.json`` ({"kh_...":"MSH-...."}), written by the
   signer, and are matched by hash so the drop-down can fill the key box after
   the ledger was re-read from the Gist. */
static void attach_plain_keys(void)
{
    WCHAR path[MAX_PATH];
    char *text8, *p8;
    HANDLE h;
    DWORD len;
    int i;

    path_beside_self(KEYS_FILE, path, MAX_PATH);
    p8 = wide_to_utf8(path);
    if (!p8) return;
    h = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING,
                    FILE_ATTRIBUTE_NORMAL, NULL);
    if (h == INVALID_HANDLE_VALUE) { free(p8); return; }
    len = GetFileSize(h, NULL);
    if (len == INVALID_FILE_SIZE || len > (1 << 20)) { CloseHandle(h); free(p8); return; }
    text8 = (char *)calloc(len + 1, 1);
    if (text8) {
        DWORD got = 0;
        ReadFile(h, text8, len, &got, NULL);
        text8[got] = 0;
    }
    CloseHandle(h);
    free(p8);
    if (!text8) return;

    for (i = 0; i < g_row_count; i++) {
        WCHAR *want = g_rows[i].key_hash;
        char *hash8, *found, *after;
        if (!want[0]) continue;
        hash8 = wide_to_utf8(want);
        if (!hash8) continue;
        found = strstr(text8, hash8);
        after = found ? found + strlen(hash8) : NULL;
        free(hash8);
        if (!after) continue;
        /* {"kh_ab12…": "MSH-2Z8X-…"} - the plain key is the next string. */
        {
            char *colon = strchr(after, ':');
            char *first = colon ? strchr(colon, '"') : NULL;
            char *last = first ? strchr(first + 1, '"') : NULL;
            if (first && last && (last - first) < 64 && (last - first) > 4) {
                int n = (int)(last - first - 1);
                WCHAR *plain = utf8_to_wide_len(first + 1, n);
                if (plain) {
                    wcsncpy(g_row_plain[i], plain, 63);
                    g_row_plain[i][63] = 0;
                    free(plain);
                }
            }
        }
    }
    free(text8);
}

/* "2026-12-12" -> "12-12-2026": the ledger stores ISO, the UI reads
   dd-MM-yyyy everywhere else, and one of the two has to give. */
static void expiry_for_ui(const WCHAR *iso, WCHAR *out, int cap)
{
    WCHAR y[8] = L"", m[8] = L"", d[8] = L"";
    if (iso && wcscmp(iso, L"lifetime") == 0) {
        _snwprintf(out, cap - 1, L"lifetime");
        out[cap - 1] = 0;
        return;
    }
    if (iso && swscanf(iso, L"%4[0-9]-%2[0-9]-%2[0-9]", y, m, d) == 3)
        _snwprintf(out, cap - 1, L"%s-%s-%s", d, m, y);
    else
        _snwprintf(out, cap - 1, L"%s", iso && iso[0] ? iso : L"-");
    out[cap - 1] = 0;
}

/* Rebuild the saved-licence list from g_rows.  The strings are only the
   fallback for accessibility tools - WM_DRAWITEM paints from g_rows. */
static void populate_rows_combo(HWND list)
{
    int i, sel = -1;
    SendMessageW(list, LB_RESETCONTENT, 0, 0);
    for (i = 0; i < g_row_count; i++) {
        WCHAR line[MAX_FIELD * 3];
        WCHAR when[32];
        const WCHAR *status = g_rows[i].status[0] ? g_rows[i].status : L"active";
        const WCHAR *shown = g_row_plain[i][0] ? g_row_plain[i] : g_rows[i].key_hint;
        expiry_for_ui(g_rows[i].expiry, when, 32);
        _snwprintf(line, MAX_FIELD * 3 - 1, L"%s | %s | %s | Exp: %s | [%s]",
                   g_rows[i].customer[0] ? g_rows[i].customer : L"(no name)",
                   shown[0] ? shown : L"-",
                   g_rows[i].pc_id[0] ? g_rows[i].pc_id : L"(unbound)",
                   when, status);
        line[MAX_FIELD * 3 - 1] = 0;
        SendMessageW(list, LB_ADDSTRING, 0, (LPARAM)line);
    }
    if (g_row_count > 0) sel = 0;
    SendMessageW(list, LB_SETCURSEL, (WPARAM)sel, 0);
}

/* Pull the live ledger out of the Gist, cache it beside the exe, refresh the
   drop-down.  The Gist is the database: a fresh admin PC restores the whole
   customer list from here on the first start. */
static BOOL sync_from_git(BOOL announce)
{
    WCHAR path[MAX_PATH];
    DWORD http_status = 0;
    char *text;
    BOOL ok = FALSE;

    if (!g_token[0]) {
        if (announce) {
            status_set(L"The token is empty - open Git Settings and paste "
                       L"your GitHub token.", RGB(0xF8, 0x71, 0x71));
        }
        return FALSE;
    }
    SetCursor(LoadCursorW(NULL, IDC_WAIT));
    text = gist_read_text(&http_status);
    SetCursor(LoadCursorW(NULL, IDC_ARROW));

    if (text) {
        path_beside_self(LICENSES_FILE, path, MAX_PATH);
        ok = write_text_file(path, text) ? TRUE : FALSE;
        parse_rows(text);
        attach_plain_keys();
        free(text);
    }
    if (g_combo) populate_rows_combo(g_combo);

    if (announce) {
        WCHAR msg[256];
        if (ok) {
            _snwprintf(msg, 255, L"Synced %d licence(s) from the Gist.",
                       g_row_count);
        } else if (http_status == 401 || http_status == 403) {
            _snwprintf(msg, 255,
                       L"Sync refused (HTTP %lu) - the token needs the 'gist' "
                       L"scope.", (unsigned long)http_status);
        } else if (http_status == 404) {
            _snwprintf(msg, 255, L"Sync failed: the Gist ID was not found.");
        } else if (http_status == 200) {
            /* The Gist answered but carries no ledger yet (the seed document is
               `{"updated_at": …, "licenses": []}`), so the local cache stands. */
            _snwprintf(msg, 255,
                       L"The Gist has no licence list yet - press Publish to "
                       L"create it.");
        } else {
            _snwprintf(msg, 255,
                       L"Sync failed (HTTP %lu) - showing the local cache.",
                       (unsigned long)http_status);
        }
        msg[255] = 0;
        status_set(msg, ok ? RGB(0x34, 0xD3, 0x99) : RGB(0xF5, 0xB5, 0x4B));
    }
    return ok;
}

/* ------------------------------------------------------------------------- */
/* Date picker + presets                                                      */
/* ------------------------------------------------------------------------- */
static void set_expiry_months(int months)
{
    SYSTEMTIME st;
    FILETIME ft;
    ULARGE_INTEGER uli, add;

    GetLocalTime(&st);
    SystemTimeToFileTime(&st, &ft);
    uli.LowPart = ft.dwLowDateTime;
    uli.HighPart = ft.dwHighDateTime;
    /* 100-ns ticks in a day, ~30.44 days a month - good enough for "1 Month". */
    add.QuadPart = (ULONGLONG)(months * 30.4375 * 86400.0 * 10000000.0);
    uli.QuadPart += add.QuadPart;
    ft.dwLowDateTime = uli.LowPart;
    ft.dwHighDateTime = uli.HighPart;
    FileTimeToSystemTime(&ft, &st);
    SendMessageW(g_date, DTM_SETSYSTEMTIME, GDT_VALID, (LPARAM)&st);
}

static void set_lifetime(void)
{
    /* A far-future date the verifier reads as "never expires". */
    SYSTEMTIME st;
    ZeroMemory(&st, sizeof(st));
    st.wYear = 2099;
    st.wMonth = 12;
    st.wDay = 31;
    SendMessageW(g_date, DTM_SETSYSTEMTIME, GDT_VALID, (LPARAM)&st);
}

static void choose_preset(int months, const WCHAR *tag)
{
    /*
     * Set the date *first*.  DTM_SETSYSTEMTIME sends DTN_DATETIMECHANGE to the
     * window, and that handler reads any change as "the seller picked a date"
     * and drops the preset tag - so writing the tag afterwards is what makes
     * Lifetime survive to the Generate click.
     */
    if (wcscmp(tag, L"lifetime") == 0) set_lifetime();
    else set_expiry_months(months);
    SetWindowLongPtrW(g_date, GWLP_USERDATA, (LONG_PTR)tag);
}

/* ------------------------------------------------------------------------- */
/* Window plumbing                                                            */
/* ------------------------------------------------------------------------- */
/* ------------------------------------------------------------------------- */
/* Chrome - everything that is not a control                                  */
/* ------------------------------------------------------------------------- */
static void fill_round(HDC dc, const RECT *r, int radius, COLORREF fill, COLORREF edge)
{
    HBRUSH b = CreateSolidBrush(fill);
    HPEN p = CreatePen(PS_SOLID, 1, edge);
    HGDIOBJ ob = SelectObject(dc, b);
    HGDIOBJ op = SelectObject(dc, p);
    RoundRect(dc, r->left, r->top, r->right, r->bottom, radius * 2, radius * 2);
    SelectObject(dc, ob);
    SelectObject(dc, op);
    DeleteObject(b);
    DeleteObject(p);
}

static void outline_round(HDC dc, const RECT *r, int radius, COLORREF edge)
{
    HPEN p = CreatePen(PS_SOLID, 1, edge);
    HGDIOBJ ob = SelectObject(dc, GetStockObject(NULL_BRUSH));
    HGDIOBJ op = SelectObject(dc, p);
    RoundRect(dc, r->left, r->top, r->right, r->bottom, radius * 2, radius * 2);
    SelectObject(dc, ob);
    SelectObject(dc, op);
    DeleteObject(p);
}

static void rule(HDC dc, int x1, int x2, int y, COLORREF c)
{
    HPEN p = CreatePen(PS_SOLID, 1, c);
    HGDIOBJ op = SelectObject(dc, p);
    MoveToEx(dc, x1, y, NULL);
    LineTo(dc, x2, y);
    SelectObject(dc, op);
    DeleteObject(p);
}

/* DrawText with the colour, font and letter-spacing already set, because GDI
   defaults to a black opaque background and that is how dark Win32 apps end
   up with black boxes behind their labels. */
static void text_at(HDC dc, const WCHAR *s, int x, int y, int w, int h,
                    HFONT f, COLORREF c, UINT flags, int extra)
{
    RECT r;
    HGDIOBJ of = SelectObject(dc, f ? f : g_font);
    int oe = SetTextCharacterExtra(dc, extra);
    SetBkMode(dc, TRANSPARENT);
    SetTextColor(dc, c);
    r.left = x; r.top = y; r.right = x + w; r.bottom = y + h;
    DrawTextW(dc, s, -1, &r, flags);
    SetTextCharacterExtra(dc, oe);
    SelectObject(dc, of);
}

/* The key on the mark: a ring, a shaft, two teeth. */
static void key_glyph(HDC dc, int x, int y, int s)
{
    HPEN pen = CreatePen(PS_SOLID, 2, RGB(0xFF, 0xFF, 0xFF));
    HGDIOBJ ob = SelectObject(dc, GetStockObject(NULL_BRUSH));
    HGDIOBJ op = SelectObject(dc, pen);
    Ellipse(dc, x, y + s - 8, x + 8, y + s);
    MoveToEx(dc, x + 6, y + s - 6, NULL);
    LineTo(dc, x + s, y);
    MoveToEx(dc, x + s - 6, y + 2, NULL);
    LineTo(dc, x + s - 3, y + 5);
    MoveToEx(dc, x + s - 9, y + 5, NULL);
    LineTo(dc, x + s - 6, y + 8);
    SelectObject(dc, op);
    SelectObject(dc, ob);
    DeleteObject(pen);
}

static void reg_ring(int x, int y, int w, int h, int radius)
{
    if (g_ring_count >= MAX_RINGS) return;
    g_rings[g_ring_count].left = x - 1;
    g_rings[g_ring_count].top = y - 1;
    g_rings[g_ring_count].right = x + w + 1;
    g_rings[g_ring_count].bottom = y + h + 1;
    g_ring_radius[g_ring_count] = radius;
    g_ring_count++;
}

static int btn_kind(HWND h)
{
    int id = GetDlgCtrlID(h);
    int i;
    for (i = 0; i < (int)(sizeof(g_btn_kinds) / sizeof(g_btn_kinds[0])); i++)
        if (g_btn_kinds[i].id == id) return g_btn_kinds[i].kind;
    return BTN_GHOST;
}

/* Hover state for an owner-drawn button: GWLP_USERDATA 1 = pointer is inside. */
static LRESULT CALLBACK btn_sub(HWND h, UINT msg, WPARAM wp, LPARAM lp,
                               UINT_PTR id, DWORD_PTR ref)
{
    (void)id; (void)ref;
    switch (msg) {
    case WM_MOUSEMOVE: {
        TRACKMOUSEEVENT t;
        t.cbSize = sizeof(t);
        t.dwFlags = TME_LEAVE;
        t.hwndTrack = h;
        t.dwHoverTime = 0;
        TrackMouseEvent(&t);
        if (!(int)(INT_PTR)GetWindowLongPtrW(h, GWLP_USERDATA)) {
            SetWindowLongPtrW(h, GWLP_USERDATA, 1);
            InvalidateRect(h, NULL, TRUE);
        }
        break; }
    case WM_MOUSELEAVE:
        SetWindowLongPtrW(h, GWLP_USERDATA, 0);
        InvalidateRect(h, NULL, TRUE);
        break;
    case WM_SETCURSOR:
        if (LOWORD(lp) == HTCLIENT) {
            SetCursor(LoadCursorW(NULL, IDC_HAND));
            return TRUE;
        }
        break;
    }
    return DefSubclassProc(h, msg, wp, lp);
}

/*
 * The date picker is the one control Windows refuses to theme: there is no
 * dark variant of SysDateTimePick32, so inside a dark window it renders as a
 * white block.  It is subclassed and painted here instead - the control keeps
 * its own value, keyboard editing and calendar drop-down (all of which are
 * forwarded), only the pixels are ours.
 */
static LRESULT CALLBACK date_sub(HWND h, UINT msg, WPARAM wp, LPARAM lp,
                                 UINT_PTR id, DWORD_PTR ref)
{
    (void)id; (void)ref;
    switch (msg) {
    case WM_ERASEBKGND:
        return 1;
    case WM_PAINT: {
        PAINTSTRUCT ps;
        HDC dc = BeginPaint(h, &ps);
        RECT r;
        SYSTEMTIME st;
        HBRUSH bg;
        int focused = (GetFocus() == h);

        GetClientRect(h, &r);
        bg = CreateSolidBrush(C_INPUT);
        FillRect(dc, &r, bg);
        DeleteObject(bg);

        if (SendMessageW(h, DTM_GETSYSTEMTIME, 0, (LPARAM)&st) == GDT_VALID) {
            WCHAR t[32];
            _snwprintf(t, 31, L"%02d-%02d-%04d", st.wDay, st.wMonth, st.wYear);
            t[31] = 0;
            text_at(dc, t, S(10), r.top, r.right - S(44), r.bottom - r.top, g_font,
                    C_INK, DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX, 0);
        }
        {
            int cx = r.right - S(19), cy = (r.top + r.bottom) / 2;
            HPEN p = CreatePen(PS_SOLID, 2, C_MUT);
            HGDIOBJ op = SelectObject(dc, p);
            MoveToEx(dc, cx - S(4), cy - S(2), NULL);
            LineTo(dc, cx, cy + S(2));
            LineTo(dc, cx + S(4), cy - S(2));
            SelectObject(dc, op);
            DeleteObject(p);
        }
        if (focused) {
            RECT f = r;
            InflateRect(&f, -S(1), -S(1));
            outline_round(dc, &f, S(6), C_BLUE);
        }
        EndPaint(h, &ps);
        return 0;
    }
    }
    return DefSubclassProc(h, msg, wp, lp);
}

/* DPI awareness has to be set before any window exists.  The toolchain's
   default manifest already carries ComCtl32 v6; a second embedded manifest
   makes ld refuse to link ("multiple non-default manifests"), so the DPI flag
   is claimed here rather than in a resource. */
static void dpi_aware(void)
{
    typedef BOOL (WINAPI *PFN_CTX)(HANDLE);
    HMODULE u = GetModuleHandleW(L"user32.dll");
    if (u) {
        PFN_CTX f = (PFN_CTX)(void *)GetProcAddress(u, "SetProcessDpiAwarenessContext");
        if (f && f((HANDLE)-4)) return;      /* PER_MONITOR_AWARE_V2 */
    }
    {
        HMODULE s = LoadLibraryW(L"shcore.dll");
        if (s) {
            typedef HRESULT (WINAPI *PFN_A)(int);
            PFN_A f = (PFN_A)(void *)GetProcAddress(s, "SetProcessDpiAwareness");
            if (f) f(2);                     /* PER_MONITOR_DPI_AWARE */
            FreeLibrary(s);
        }
    }
}

/* The caption bar is drawn by DWM, so it has to be asked for separately. */
static void dark_title(HWND hwnd)
{
    typedef HRESULT (WINAPI *PFN_DWM)(HWND, DWORD, LPCVOID, DWORD);
    HMODULE d = LoadLibraryW(L"dwmapi.dll");
    if (!d) return;
    {
        PFN_DWM f = (PFN_DWM)(void *)GetProcAddress(d, "DwmSetWindowAttribute");
        BOOL on = TRUE;
        if (f) {
            if (FAILED(f(hwnd, 20, &on, sizeof(on))))
                f(hwnd, 19, &on, sizeof(on));   /* pre-20H1 attribute id */
        }
    }
    FreeLibrary(d);
}

/* ------------------------------------------------------------------------- */
/* Control factory                                                            */
/* ------------------------------------------------------------------------- */
static HWND add_label(HWND parent, const WCHAR *text, int x, int y, int w, int h)
{
    HWND c = CreateWindowExW(0, L"STATIC", text, WS_CHILD | WS_VISIBLE,
                             x, y, w, h, parent, NULL, g_inst, NULL);
    SendMessageW(c, WM_SETFONT, (WPARAM)g_font_small, TRUE);
    return c;
}

#ifndef EM_SETCUEBANNER
#define EM_SETCUEBANNER 0x1501
#endif

static void cue(HWND h, const WCHAR *text)
{
    SendMessageW(h, EM_SETCUEBANNER, TRUE, (LPARAM)text);
}

static HWND add_edit(HWND parent, int id, int x, int y, int w, int h, DWORD extra)
{
    HWND c = CreateWindowExW(0, L"EDIT", L"",
                             WS_CHILD | WS_VISIBLE | WS_TABSTOP | ES_AUTOHSCROLL | extra,
                             x, y, w, h, parent, (HMENU)(INT_PTR)id, g_inst, NULL);
    SendMessageW(c, WM_SETFONT, (WPARAM)g_font, TRUE);
    /* No WS_EX_CLIENTEDGE: the border is drawn by the window instead, in the
       palette's own hairline colour rather than the system's light bevel.  The
       fill comes from WM_CTLCOLOREDIT, which this window answers. */
    return c;
}

/* The saved licences are a list, not a one-line drop-down: every row shows
   the customer, the key hint, the expiry and the status at a glance. */
static HWND add_list(HWND parent, int id, int x, int y, int w, int h)
{
    HWND c = CreateWindowExW(0, L"LISTBOX", L"",
                             WS_CHILD | WS_VISIBLE | WS_TABSTOP | WS_VSCROLL
                                 | LBS_NOTIFY | LBS_OWNERDRAWFIXED | LBS_HASSTRINGS
                                 | LBS_NOINTEGRALHEIGHT,
                             x, y, w, h, parent, (HMENU)(INT_PTR)id, g_inst, NULL);
    SendMessageW(c, WM_SETFONT, (WPARAM)g_font_small, TRUE);
    SendMessageW(c, LB_SETITEMHEIGHT, 0, (LPARAM)S(28));
    return c;
}

static HWND add_button(HWND parent, int id, const WCHAR *text,
                       int x, int y, int w, int h, HFONT font)
{
    HWND c = CreateWindowExW(0, L"BUTTON", text,
                             WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_OWNERDRAW,
                             x, y, w, h, parent, (HMENU)(INT_PTR)id, g_inst, NULL);
    SendMessageW(c, WM_SETFONT, (WPARAM)(font ? font : g_font), TRUE);
    SetWindowSubclass(c, btn_sub, (UINT_PTR)id, 0);
    return c;
}

/* ------------------------------------------------------------------------- */
/* The window                                                                 */
/* ------------------------------------------------------------------------- */
static void build_ui(HWND hwnd)
{
    const int W = S(CONTENT);          /* 580 logical px */
    const int X2 = S(PAD) + W;
    const int P = S(PAD);
    int y;

    /* Header: the mark and the wordmark are painted, the button is real. */
    add_button(hwnd, IDC_GIT, L"Git settings", X2 - S(104), S(14), S(104), S(28), g_font_small);

    /* ---- mint ---------------------------------------------------------- */
    y = S(90);
    add_label(hwnd, L"Customer name", P, y, W, S(16));
    g_name = add_edit(hwnd, IDC_NAME, P, y + S(18), W, S(32), 0);
    cue(g_name, L"e.g. Priya Sharma");
    reg_ring(P, y + S(18), W, S(32), S(6));

    y = S(148);
    add_label(hwnd, L"PC ID", P, y, S(200), S(16));
    g_pcid = add_edit(hwnd, IDC_PCID, P, y + S(18), W - S(84), S(38), 0);
    SendMessageW(g_pcid, WM_SETFONT, (WPARAM)g_font_mono, TRUE);
    cue(g_pcid, L"OC-XXXX-XXXX-XXXX");
    reg_ring(P, y + S(18), W - S(84), S(38), S(7));
    add_button(hwnd, IDC_PASTE, L"Paste", X2 - S(76), y + S(20), S(76), S(34), g_font_small);
    g_pc_hint = add_label(hwnd, L"", P, y + S(62), W, S(15));

    /* ---- expiry -------------------------------------------------------- */
    y = S(236);
    add_label(hwnd, L"Expiry", P, y, S(120), S(16));
    g_date = CreateWindowExW(0, DATETIMEPICK_CLASSW, NULL,
                             WS_CHILD | WS_VISIBLE | WS_TABSTOP | DTS_SHORTDATEFORMAT,
                             P, y + S(18), S(232), S(32), hwnd,
                             (HMENU)(INT_PTR)IDC_DATE, g_inst, NULL);
    SendMessageW(g_date, WM_SETFONT, (WPARAM)g_font, TRUE);
    /*
     * Pin the display to dd-MM-yyyy.  Without a format the picker follows the
     * Windows region, so a seller on a US-locale box saw "11-12-2026" and
     * could not tell November from December in a date that decides a
     * customer's expiry.
     */
    SendMessageW(g_date, DTM_SETFORMATW, 0, (LPARAM)L"dd-MM-yyyy");
    SetWindowSubclass(g_date, date_sub, (UINT_PTR)IDC_DATE, 0);
    reg_ring(P, y + S(18), S(232), S(32), S(6));
    set_expiry_months(1);

    {
        int bw = S(80), gap = S(6);
        add_button(hwnd, IDC_ONEMONTH,   L"1 month",  P + S(242), y + S(20), bw, S(28), g_font_small);
        add_button(hwnd, IDC_THREEMONTH, L"3 months", P + S(242) + bw + gap, y + S(20), bw, S(28), g_font_small);
        add_button(hwnd, IDC_ONEYEAR,    L"1 year",   P + S(242) + (bw + gap) * 2, y + S(20), bw, S(28), g_font_small);
        add_button(hwnd, IDC_LIFETIME,   L"Lifetime", P + S(242) + (bw + gap) * 3, y + S(20), bw, S(28), g_font_small);
    }

    /* ---- the one big action -------------------------------------------- */
    add_button(hwnd, IDC_GO, L"Generate & copy key", P, S(294), W, S(44), g_font_bold);

    /* ---- the key ------------------------------------------------------- */
    add_label(hwnd, L"Licence key", P, S(362), S(200), S(16));
    g_keybox = CreateWindowExW(0, L"EDIT", L"",
                               WS_CHILD | WS_VISIBLE | ES_READONLY | ES_CENTER,
                               P, S(380), W, S(44), hwnd,
                               (HMENU)(INT_PTR)IDC_KEYBOX, g_inst, NULL);
    SendMessageW(g_keybox, WM_SETFONT, (WPARAM)g_font_key, TRUE);
    cue(g_keybox, L"the minted key appears here");
    reg_ring(P, S(380), W, S(44), S(9));

    /* ---- saved licences ------------------------------------------------ */
    /* The list owns the full width; Sync sits on the section line, where a
       secondary action belongs, instead of orphaned beside the box. */
    add_button(hwnd, IDC_SYNC, L"Sync", X2 - S(68), S(444), S(68), S(22), g_font_small);
    g_combo = add_list(hwnd, IDC_ROWS, P, S(474), W, S(84));
    reg_ring(P, S(474), W, S(84), S(8));

    add_label(hwnd, L"Target key / customer / PC ID", P, S(570), S(320), S(16));
    g_revoke = add_edit(hwnd, IDC_REVOKE_EDIT, P, S(588), W, S(32), 0);
    cue(g_revoke, L"key, customer name or PC ID");
    reg_ring(P, S(588), W, S(32), S(6));

    {
        int bw = (W - S(8)) / 2;
        add_button(hwnd, IDC_REVOKE, L"Revoke", P, S(630), bw, S(30), g_font_small);
        add_button(hwnd, IDC_DELETE, L"Delete", P + bw + S(8), S(630), bw, S(30), g_font_small);
    }
    add_button(hwnd, IDC_PUBLISH, L"Git push / publish", P, S(668), W, S(40), g_font_bold);

    g_status = CreateWindowExW(0, L"STATIC", L"Ready.",
                               WS_CHILD | WS_VISIBLE | SS_ENDELLIPSIS
                                   | SS_CENTERIMAGE | SS_NOPREFIX,
                               P, S(730), W - S(240), S(30), hwnd, NULL, g_inst, NULL);
    SendMessageW(g_status, WM_SETFONT, (WPARAM)g_font, TRUE);
    g_gist_label = add_label(hwnd, L"", X2 - S(232), S(737), S(232), S(16));
}

static COLORREF status_color(const WCHAR *st)
{
    if (!st || !st[0]) return C_MUT;
    if (wcscmp(st, L"active") == 0) return C_OK;
    if (wcscmp(st, L"revoked") == 0) return C_BAD;
    if (wcscmp(st, L"expired") == 0) return C_BAD;
    if (wcscmp(st, L"expiring") == 0) return C_WARN;
    return C_MUT;
}

/* One saved licence: customer, key hint, expiry, status - four columns so the
   list can be scanned instead of read. */
static void draw_licence_row(const DRAWITEMSTRUCT *dis)
{
    RECT r = dis->rcItem;
    int i = (int)dis->itemID;
    int sel = (dis->itemState & ODS_SELECTED) != 0;
    int hintW = S(72), expW = S(84), stW = S(68), custW;
    WCHAR when[32], st[32];
    COLORREF tone;
    HBRUSH bg;

    if (i < 0 || i >= g_row_count) return;

    {
        RECT row = r;
        InflateRect(&row, -S(1), 0);
        bg = CreateSolidBrush(sel ? RGB(0x1A, 0x2B, 0x46) : C_INPUT);
        FillRect(dis->hDC, &row, bg);
        DeleteObject(bg);
    }

    if (sel) {
        RECT bar = r;
        bar.right = bar.left + S(2);
        bg = CreateSolidBrush(C_BLUE);
        FillRect(dis->hDC, &bar, bg);
        DeleteObject(bg);
    }

    custW = (r.right - r.left) - S(18) - hintW - expW - stW;

    text_at(dis->hDC, g_rows[i].customer[0] ? g_rows[i].customer : L"(no name)",
            r.left + S(9), r.top, custW, r.bottom - r.top, g_font_small,
            sel ? C_INK : C_INK2,
            DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX, 0);

    {
        const WCHAR *hint = g_rows[i].key_hint[0] ? g_rows[i].key_hint : L"-";
        text_at(dis->hDC, hint,
                r.left + S(9) + custW, r.top, hintW, r.bottom - r.top, g_font_mono,
                C_MUT, DT_RIGHT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX, 0);
    }

    expiry_for_ui(g_rows[i].expiry, when, 32);
    text_at(dis->hDC, when, r.left + S(9) + custW + hintW, r.top, expW,
            r.bottom - r.top, g_font_small, C_MUT,
            DT_RIGHT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX, 0);

    st[0] = 0;
    _snwprintf(st, 31, L"%s", g_rows[i].status[0] ? g_rows[i].status : L"active");
    tone = status_color(st);
    {
        int cy = (r.top + r.bottom) / 2;
        int cx = r.left + S(9) + custW + hintW + expW + S(12);
        HGDIOBJ ob, op;
        bg = CreateSolidBrush(tone);
        ob = SelectObject(dis->hDC, bg);
        op = SelectObject(dis->hDC, GetStockObject(NULL_PEN));
        Ellipse(dis->hDC, cx, cy - S(3), cx + S(6), cy + S(3));
        SelectObject(dis->hDC, ob);
        SelectObject(dis->hDC, op);
        DeleteObject(bg);
        text_at(dis->hDC, st, cx + S(12), r.top, stW - S(12), r.bottom - r.top,
                g_font_small, tone, DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX, 0);
    }
}

static LRESULT CALLBACK wnd_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp)
{
    switch (msg) {
    case WM_CREATE:
        g_main = hwnd;
        build_ui(hwnd);
        return 0;

    /* The date picker tells us the seller changed the date (a calendar click,
       a typed value) with DTN_DATETIMECHANGE.  That invalidates the preset
       tag choose_preset stored, so drop it and Generate sends "none".  Only a
       valid date counts; GDT_NONE (the DTS_SHOWNONE empty state) is not a
       date.  Every other notification must reach the default handler. */
    case WM_NOTIFY: {
        NMHDR *hdr = (NMHDR *)lp;
        if (hdr->idFrom == (UINT_PTR)IDC_DATE &&
            hdr->code == DTN_DATETIMECHANGE) {
            NMDATETIMECHANGE *dt = (NMDATETIMECHANGE *)lp;
            if (dt->dwFlags == GDT_VALID)
                SetWindowLongPtrW(g_date, GWLP_USERDATA, 0);
            return 0;
        }
        break;
    }

    case WM_COMMAND:
        switch (LOWORD(wp)) {
        case IDC_GIT:
            if (show_git_settings(hwnd)) {
                /* Killed the "I just saved it and it still says no Gist"
                   round trip: save -> sync -> list, in one action. */
                show_gist_in_footer();
                sync_from_git(TRUE);
            }
            return 0;
        case IDC_PCID:
            if (HIWORD(wp) == EN_CHANGE) pc_validate();
            return 0;
        case IDC_PASTE:
            if (OpenClipboard(hwnd)) {
                HANDLE h = GetClipboardData(CF_UNICODETEXT);
                if (h) {
                    const WCHAR *text = (const WCHAR *)GlobalLock(h);
                    if (text) {
                        SetWindowTextW(g_pcid, text);
                        GlobalUnlock(h);
                        status_set(L"PC ID pasted.", RGB(0x34, 0xD3, 0x99));
                    }
                }
                CloseClipboard();
            }
            return 0;
        case IDC_ONEMONTH:
            choose_preset(1, L"1month");
            return 0;
        case IDC_THREEMONTH:
            choose_preset(3, L"3months");
            return 0;
        case IDC_ONEYEAR:
            choose_preset(12, L"1year");
            return 0;
        case IDC_LIFETIME:
            choose_preset(0, L"lifetime");
            return 0;
        case IDC_GO:
            /* The preset tag is left for choose_preset / WM_NOTIFY to own: a
               calendar click already cleared it, so on_generate reads exactly
               what the seller selected. */
            on_generate();
            return 0;
        case IDC_REVOKE:
            on_revoke();
            return 0;
        case IDC_DELETE:
            on_delete();
            return 0;
        case IDC_SYNC:
            sync_from_git(TRUE);
            return 0;
        case IDC_ROWS:
            if (HIWORD(wp) == LBN_SELCHANGE) on_row_selected();
            return 0;
        case IDC_PUBLISH:
            on_publish();
            return 0;
        }
        return 0;

    case WM_CTLCOLOREDIT: {
        HDC dc = (HDC)wp;
        SetBkColor(dc, C_INPUT);
        SetTextColor(dc, C_INK);
        return (LRESULT)g_brush_input;
    }

    case WM_CTLCOLORSTATIC: {
        HDC dc = (HDC)wp;
        HWND who = (HWND)lp;
        SetBkColor(dc, C_PAGE);
        if (who == g_keybox) {                 /* read-only edits come here */
            SetBkColor(dc, C_INPUT_HI);
            SetTextColor(dc, C_INK);
            return (LRESULT)g_brush_key;
        }
        if (who == g_status) {
            SetTextColor(dc, g_status_color);
            return (LRESULT)g_bg;
        }
        if (who == g_pc_hint) {
            SetTextColor(dc, g_pc_hint_color);
            return (LRESULT)g_bg;
        }
        SetTextColor(dc, C_MUT);
        return (LRESULT)g_bg;
    }

    case WM_CTLCOLORLISTBOX: {
        HDC dc = (HDC)wp;
        SetBkColor(dc, C_INPUT);
        SetTextColor(dc, C_INK2);
        return (LRESULT)g_brush_input;
    }

    case WM_CTLCOLORBTN:
        SetBkColor((HDC)wp, C_PAGE);
        return (LRESULT)g_bg;

    /* Owner-drawn buttons.  One painter for every button in the window, so a
       new button only needs its id in g_btn_kinds. */
    case WM_DRAWITEM: {
        DRAWITEMSTRUCT *dis = (DRAWITEMSTRUCT *)lp;
        int kind;

        if (dis->CtlID == IDC_ROWS) {
            draw_licence_row(dis);
            return TRUE;
        }
        kind = btn_kind(dis->hwndItem);
        int hot = (int)(INT_PTR)GetWindowLongPtrW(dis->hwndItem, GWLP_USERDATA) != 0;
        int down = (dis->itemState & ODS_SELECTED) != 0;
        int off = (dis->itemState & ODS_DISABLED) != 0;
        RECT r = dis->rcItem;
        COLORREF fill, edge, ink;
        HFONT font = (HFONT)SendMessageW(dis->hwndItem, WM_GETFONT, 0, 0);
        WCHAR label[128];
        HBRUSH pb;

        if (off) {
            fill = C_PAGE; edge = C_HAIR_SOFT; ink = C_FAINT;
        } else if (kind == BTN_PRIMARY) {
            fill = down ? RGB(0x25, 0x5C, 0xBD) : hot ? C_BLUE_HI : C_BLUE;
            edge = fill;
            ink = RGB(0xFF, 0xFF, 0xFF);
        } else if (kind == BTN_OUTLINE) {
            fill = hot ? RGB(0x1C, 0x2B, 0x44) : RGB(0x16, 0x22, 0x36);
            edge = RGB(0x3A, 0x6C, 0xC0);
            ink = RGB(0x9C, 0xC0, 0xFF);
        } else if (kind == BTN_DANGER) {
            fill = hot ? RGB(0x3A, 0x1E, 0x21) : RGB(0x2A, 0x18, 0x1A);
            edge = RGB(0x6B, 0x32, 0x36);
            ink = C_BAD;
        } else {
            fill = down ? RGB(0x1B, 0x1F, 0x26) : hot ? C_GHOST_HI : C_GHOST;
            edge = C_HAIR;
            ink = C_INK;
        }

        /* The rounded corners need the page colour behind them: a control's
           client area starts out undefined, it does not inherit the parent. */
        pb = CreateSolidBrush(C_PAGE);
        FillRect(dis->hDC, &r, pb);
        DeleteObject(pb);

        fill_round(dis->hDC, &r, 6, fill, edge);
        GetWindowTextW(dis->hwndItem, label, 128);
        /* DT_NOPREFIX: "Generate & copy key" must print its ampersand, not
           underline the "c". */
        text_at(dis->hDC, label, r.left, r.top + (down ? 1 : 0),
                r.right - r.left, r.bottom - r.top, font ? font : g_font,
                ink, DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX, 0);

        if (dis->itemState & ODS_FOCUS) {
            RECT f = r;
            InflateRect(&f, -3, -3);
            outline_round(dis->hDC, &f, 4,
                          kind == BTN_PRIMARY ? RGB(0xFF, 0xFF, 0xFF) : C_BLUE);
        }
        return TRUE;
    }

    /* Header, section labels, rules and field outlines.  Everything painted
       here sits behind the controls, which is why the field borders are drawn
       one pixel outside each control's rect. */
    case WM_PAINT: {
        PAINTSTRUCT ps;
        HDC dc = BeginPaint(hwnd, &ps);
        RECT m;
        int i;

        m.left = S(PAD); m.top = S(14); m.right = S(PAD + 26); m.bottom = S(40);
        fill_round(dc, &m, S(7), C_BLUE, RGB(0x1D, 0x4E, 0xD8));
        key_glyph(dc, S(PAD + 7), S(21), S(13));

        text_at(dc, L"KeyMaker", S(PAD + 38), S(9), S(300), S(20), g_font_title, C_INK,
                DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX, 0);
        text_at(dc, L"Meesho Guard licences", S(PAD + 38), S(30), S(300), S(16),
                g_font_small, C_MUT, DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX, 0);

        rule(dc, S(PAD), S(PAD + CONTENT), S(56), C_HAIR);
        text_at(dc, L"MINT A KEY", S(PAD), S(68), S(300), S(14), g_font_eyebrow, C_MUT,
                DT_LEFT | DT_SINGLELINE | DT_NOPREFIX, 1);
        rule(dc, S(PAD), S(PAD + CONTENT), S(442), C_HAIR_SOFT);
        text_at(dc, L"SAVED LICENCES", S(PAD), S(449), S(300), S(14), g_font_eyebrow, C_MUT,
                DT_LEFT | DT_SINGLELINE | DT_NOPREFIX, 1);
        rule(dc, S(PAD), S(PAD + CONTENT), S(722), C_HAIR);

        for (i = 0; i < g_ring_count; i++)
            outline_round(dc, &g_rings[i], g_ring_radius[i], C_EDGE);

        EndPaint(hwnd, &ps);
        return 0;
    }

    case WM_CLOSE:
        DestroyWindow(hwnd);
        return 0;

    case WM_DESTROY:
        PostQuitMessage(0);
        return 0;
    }
    return DefWindowProcW(hwnd, msg, wp, lp);
}

int WINAPI WinMain(HINSTANCE inst, HINSTANCE prev, LPSTR cmd, int show)
{
    WNDCLASSEXW wc;
    HWND hwnd;
    MSG msg;
    INITCOMMONCONTROLSEX icc;

    (void)prev; (void)cmd;
    g_inst = inst;
    dpi_aware();

    /* Read the screen scale before creating anything: every size below is
       passed through S(), and the manifest asks Windows not to stretch us. */
    {
        HDC screen = GetDC(NULL);
        if (screen) {
            g_dpi = GetDeviceCaps(screen, LOGPIXELSX);
            ReleaseDC(NULL, screen);
        }
        if (g_dpi < 96) g_dpi = 96;
    }

    icc.dwSize = sizeof(icc);
    icc.dwICC = ICC_DATE_CLASSES | ICC_STANDARD_CLASSES;
    InitCommonControlsEx(&icc);

    /* One type scale: values, labels, eyebrows, and mono for ids and keys. */
    g_font = CreateFontW(S(-14), 0, 0, 0, FW_NORMAL, 0, 0, 0, DEFAULT_CHARSET,
                         OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                         CLEARTYPE_QUALITY, DEFAULT_PITCH, L"Segoe UI");
    g_font_bold = CreateFontW(S(-15), 0, 0, 0, FW_SEMIBOLD, 0, 0, 0, DEFAULT_CHARSET,
                              OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                              CLEARTYPE_QUALITY, DEFAULT_PITCH, L"Segoe UI");
    g_font_small = CreateFontW(S(-12), 0, 0, 0, FW_NORMAL, 0, 0, 0, DEFAULT_CHARSET,
                               OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                               CLEARTYPE_QUALITY, DEFAULT_PITCH, L"Segoe UI");
    g_font_title = CreateFontW(S(-19), 0, 0, 0, FW_SEMIBOLD, 0, 0, 0, DEFAULT_CHARSET,
                               OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                               CLEARTYPE_QUALITY, DEFAULT_PITCH, L"Segoe UI");
    g_font_eyebrow = CreateFontW(S(-11), 0, 0, 0, FW_BOLD, 0, 0, 0, DEFAULT_CHARSET,
                                 OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                                 CLEARTYPE_QUALITY, DEFAULT_PITCH, L"Segoe UI");
    g_font_mono = CreateFontW(S(-13), 0, 0, 0, FW_NORMAL, 0, 0, 0, DEFAULT_CHARSET,
                              OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                              CLEARTYPE_QUALITY, DEFAULT_PITCH, L"Consolas");
    g_font_key = CreateFontW(S(-21), 0, 0, 0, FW_BOLD, 0, 0, 0, DEFAULT_CHARSET,
                             OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                             CLEARTYPE_QUALITY, DEFAULT_PITCH, L"Consolas");
    g_bg = CreateSolidBrush(C_PAGE);
    g_brush_input = CreateSolidBrush(C_INPUT);
    g_brush_key = CreateSolidBrush(C_INPUT_HI);

    ZeroMemory(&wc, sizeof(wc));
    wc.cbSize = sizeof(wc);
    wc.lpfnWndProc = wnd_proc;
    wc.hInstance = inst;
    wc.hCursor = LoadCursorW(NULL, IDC_ARROW);
    wc.hbrBackground = g_bg;
    wc.lpszClassName = L"KeyMakerWnd";
    wc.hIcon = LoadIconW(NULL, IDI_APPLICATION);
    if (!RegisterClassExW(&wc)) return 1;

    /* The window is fixed size: no resize, no maximise. */
    /* WINDOW_W x WINDOW_H is the *client* area the layout is drawn for, so
       the frame is measured instead of guessed - caption height changes with
       DPI and the bottom row used to fall off the edge on scaled displays. */
    {
        RECT wr;
        DWORD style = WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX;
        wr.left = 0; wr.top = 0; wr.right = S(WINDOW_W); wr.bottom = S(WINDOW_H);
        AdjustWindowRectEx(&wr, style, FALSE, 0);
        hwnd = CreateWindowExW(0, L"KeyMakerWnd", APP_TITLE, style,
                               CW_USEDEFAULT, CW_USEDEFAULT,
                               wr.right - wr.left, wr.bottom - wr.top,
                               NULL, NULL, inst, NULL);
    }
    if (!hwnd) return 1;
    dark_title(hwnd);

    config_load();
    show_gist_in_footer();

    ShowWindow(hwnd, show);
    UpdateWindow(hwnd);

    /* Cloud-first: a reset admin PC has no local list at all, so the ledger is
       pulled from the Gist as soon as the window exists.  Offline just keeps
       the local cache, and the seller can retry with the Sync button. */
    if (g_gist[0] && g_token[0]) {
        sync_from_git(FALSE);
        if (g_row_count > 0) {
            WCHAR msg[192];
            _snwprintf(msg, 191, L"Restored %d licence(s) from the Gist.", g_row_count);
            msg[191] = 0;
            status_set(msg, RGB(0x34, 0xD3, 0x99));
        }
    } else if (g_combo) {
        /* No credentials yet: still show whatever is cached beside the exe. */
        WCHAR path[MAX_PATH];
        char *text8 = NULL;
        HANDLE h;
        DWORD len, got = 0;
        path_beside_self(LICENSES_FILE, path, MAX_PATH);
        {
            char *p8 = wide_to_utf8(path);
            if (p8) {
                h = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, NULL,
                                OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
                free(p8);
                if (h != INVALID_HANDLE_VALUE) {
                    len = GetFileSize(h, NULL);
                    if (len != INVALID_FILE_SIZE && len < (1 << 20)) {
                        text8 = (char *)calloc(len + 1, 1);
                        if (text8) {
                            ReadFile(h, text8, len, &got, NULL);
                            text8[got] = 0;
                        }
                    }
                    CloseHandle(h);
                }
            }
        }
        if (text8) {
            parse_rows(text8);
            attach_plain_keys();
            populate_rows_combo(g_combo);
            free(text8);
        }
    }

    while (GetMessageW(&msg, NULL, 0, 0) > 0) {
        if (!IsDialogMessageW(hwnd, &msg)) {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
    }
    return (int)msg.wParam;
}
