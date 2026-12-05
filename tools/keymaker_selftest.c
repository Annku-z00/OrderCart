/*
 * keymaker_selftest.c - proof that KeyMaker's JSON layer round-trips a ledger.
 * ==========================================================================
 *
 * The one path in the seller's tool that can silently corrupt the online
 * licence database is the C string plumbing around the Gist:
 *
 *     licenses.json --utf8_to_wide--> json_escape_utf8 --> PATCH body
 *     GitHub answer --> json_get_string("content") --> back to the ledger text
 *
 * A single unescaped quote or a raw newline in that body would make GitHub
 * store a broken ledger - every key minted afterwards would fail to verify in
 * OrderCart.  A GitHub token is not needed to prove it, because the escaping
 * and the PATCH body shape are pure functions: this harness #includes
 * KeyMaker.c (so it calls the *real* statics, not copies) and checks them.
 *
 * Build and run (console subsystem; KeyMaker.c's WinMain is simply unused):
 *
 *     gcc tools/keymaker_selftest.c -o keymaker_selftest.exe -mconsole \
 *         -std=gnu99 -lcomctl32 -lwinhttp -lcrypt32 -lbcrypt -lshlwapi \
 *         -lshell32 -lgdi32 -luser32
 *
 * `tests/test_keymaker_payload.py` does exactly that, runs it, and also feeds
 * the printed body to Python's json module - a real JSON parser - so the
 * escaping is judged by something other than the code that produced it.
 * Exit code 0 means PASS; the markers are the machine-readable part.
 */

#include "../admin_keymaker/KeyMaker.c"

static int g_fail = 0;

static void expect_true(const char *what, int condition)
{
    if (condition) {
        printf("ok   %s\n", what);
    } else {
        printf("FAIL %s\n", what);
        g_fail++;
    }
}

static void expect_text(const char *what, const char *got, const char *want)
{
    if (got && strcmp(got, want) == 0) {
        printf("ok   %s\n", what);
        return;
    }
    printf("FAIL %s\n     got:  %s\n     want: %s\n", what,
           got ? got : "(null)", want);
    g_fail++;
}

/*
 * The two directions of the wire format, without touching the network.
 *
 *   publish:  ledger --build_publish_body-->  {"files":{"gistfile1.txt":{...}}}
 *   read:     the same shape as GitHub Echo it back, picked out exactly the way
 *             gist_read_text() does (wcsstr for the file name, then "content").
 */
static char *round_trip(const char *ledger)
{
    char *body = build_publish_body(ledger);
    WCHAR *wide, *at, *content;
    char *back;

    if (!body) return NULL;

    /* Publish side: the body must be one line of JSON, nothing else. */
    expect_true("body carries no raw newline", strpbrk(body, "\r\n") == NULL);

    /* Read side: GitHub answers {"files":{"gistfile1.txt":{"content":"…"}}}. */
    {
        size_t need = strlen(body) + 64;
        char *buffer = (char *)calloc(need, 1);
        if (!buffer) {
            free(body);
            return NULL;
        }
        sprintf(buffer, "{\"files\":{%s}}", strstr(body, "\"gistfile1.txt\""));
        wide = utf8_to_wide(buffer);
        free(buffer);
    }
    free(body);
    if (!wide) return NULL;

    at = wcsstr(wide, GIST_FILE);
    if (!at) {
        free(wide);
        return NULL;
    }
    content = json_get_string(at, L"content");
    free(wide);
    if (!content) return NULL;

    back = wide_to_utf8(content);
    free(content);
    return back;
}

int main(void)
{
    /* A ledger shaped like msguard/ledger.py writes it: nested objects, a
     * base64 signature (which brings '+' and '=' and '/'), no spaces. */
    static const char *ledger =
        "{\"rows\":[{\"expires\":\"2026-12-12\",\"issued\":\"2026-11-11\","
        "\"key_hash\":\"kh_115ac7f0d2\",\"key_hint\":\"MSH-2PR6-KB7Q-K3QD\","
        "\"pc_id\":\"4A0CEB3E6C65\",\"status\":\"active\"}],"
        "\"version\":2}";
    char *back;

    printf("KeyMaker JSON self-test\n");
    printf("-----------------------\n");

    /* 1. A plain ledger survives publish -> read byte for byte. */
    back = round_trip(ledger);
    expect_text("plain ledger round-trips", back, ledger);
    free(back);

    /* 2. The awkward characters: quotes, backslashes, tab, CRLF, UTF-8. */
    {
        static const char *hairy =
            "line one \"quoted\" back\\slash\ttabbed\r\n"
            "utf8 \xC3\xA9\xE2\x9C\x93 (é✓) end";
        back = round_trip(hairy);
        expect_text("quotes/backslashes/tab/CRLF/utf8 round-trip", back, hairy);
        free(back);
    }

    /* 3. The PATCH body is exactly the shape GitHub's Gist API expects. */
    {
        char *body = build_publish_body(ledger);
        expect_true("publish body is not NULL", body != NULL);
        if (body) {
            size_t n = strlen(body);
            expect_true("body starts with {\"files\":{\"gistfile1.txt\":{",
                        strncmp(body,
                                "{\"files\":{\"gistfile1.txt\":{\"content\":\"",
                                strlen("{\"files\":{\"gistfile1.txt\":{\"content\":\""))
                            == 0);
            expect_true("body closes with \"}}}",
                        n > 4 && strcmp(body + n - 4, "\"}}}") == 0);
            printf("BODY-BEGIN\n%s\nBODY-END\n", body);
            free(body);
        }
    }

    /* 4. Nothing to publish -> nothing to send (never an empty PATCH). */
    expect_true("NULL text builds no body", build_publish_body(NULL) == NULL);
    expect_true("empty text builds no body", build_publish_body("") == NULL);

    /* 5. The escaping itself: control bytes become \u00XX, and a quote is
     *    backslash-escaped, so the payload can never be split in half. */
    {
        WCHAR *wide = utf8_to_wide("a\"b\\c\nd");
        char *escaped = wide ? json_escape_utf8(wide) : NULL;
        free(wide);
        expect_text("escaping", escaped, "a\\\"b\\\\c\\u000ad");
        free(escaped);
    }

    /* 6. The counts the signer reports are **bare numbers** ("revoked": 3) and
     *    json_get_string() cannot read those - it only copies quoted values.
     *    Revoke / Delete use the count in the status line ("Revoked 3
     *    licence(s)"), so the number reader is checked here. */
    {
        static const WCHAR *answer =
            L"{\"ok\": true, \"revoked\": 3, \"removed\": 12, \"document\": \"ledger\"}";
        WCHAR *value;
        char *text;

        value = json_get_number(answer, L"revoked");
        text = value ? wide_to_utf8(value) : NULL;
        expect_text("a bare count reads as text", text, "3");
        free(text);
        free(value);

        value = json_get_number(answer, L"removed");
        text = value ? wide_to_utf8(value) : NULL;
        expect_text("a two-digit count reads whole", text, "12");
        free(text);
        free(value);

        value = json_get_number(L"{\"revoked\":\"7\"}", L"revoked");
        text = value ? wide_to_utf8(value) : NULL;
        expect_text("a quoted count reads the same", text, "7");
        free(text);
        free(value);

        expect_true("a count that is not there is NULL",
                    json_get_number(answer, L"deleted") == NULL);
        expect_true("a non-number is not invented",
                    json_get_number(L"{\"revoked\": true}", L"revoked") == NULL);
        expect_true("no answer at all is NULL",
                    json_get_number(NULL, L"revoked") == NULL);
    }

    printf("LEDGER-BEGIN\n%s\nLEDGER-END\n", ledger);
    printf("SELFTEST: %s\n", g_fail ? "FAIL" : "PASS");
    return g_fail ? 1 : 0;
}
