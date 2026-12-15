/* Deterministic CLI fixture. Each JSON key and value gets a separate process. */
#include <err.h>
#include <libgen.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static const char *argument(char **argv, const char *option) {
    for (; *argv; argv++)
        if (!strcmp(*argv, option))
            return argv[1] ? argv[1] : "";
    return NULL;
}

static void quote(FILE *out, const char *text, int redact) {
    if (!text) {
        fputs("null", out);
        return;
    }
    fputc('"', out);
    while (*text) {
        if (redact && !strncmp(text, SECRET, strlen(SECRET))) {
            fputs("[MASKED]", out);
            text += strlen(SECRET);
            continue;
        }
        unsigned char ch = (unsigned char)*text++;
        const char *controls = "\"\\\b\f\n\r\t";
        const char *escape = strchr(controls, ch);
        if (escape)
            fprintf(out, "\\%c", "\"\\bfnrt"[escape - controls]);
        else if (ch < 0x20)
            fprintf(out, "\\u00%02x", ch);
        else
            fputc(ch, out);
    }
    fputc('"', out);
}

static void record(const char *file, const char *text, const char *source) {
    FILE *out = fopen(file, "a");
    if (!out)
        err(1, "%s", file);
    if (source) {
        fputs("{\"source\": ", out);
        quote(out, source, 0);
        fputs(", \"text\": ", out);
    }
    quote(out, text, 0);
    fputs(source ? "}\n" : "\n", out);
    if (ferror(out) || fclose(out))
        err(1, "%s", file);
}

static const char *verdict(int denied) {
    return denied ? "deny" : "pass";
}

int main(int argc, char **argv) {
    const char *mode = getenv("AW_DSH_TEST_CASE");
    if (!mode || chdir(dirname(argv[0])))
        errx(1, "missing scanner fixture environment");
    const char *command = argument(argv + 1, "--code");
    if (command) {
        record("scanned.jsonl", command, NULL);
        if (!strcmp(mode, "security-error") || !strcmp(mode, "shell_required_failure"))
            return 7;
        int denied = !strcmp(command, "forbidden") || !strcmp(mode, "native-override") ||
                     !strcmp(mode, "shell_denied") ||
                     (!strcmp(mode, "shell_changed_after_check") && strstr(command, "late.marker")) ||
                     (!strcmp(mode, "retry-denied") && strstr(command, "TOKENLESS_AGENT_ID="));
        printf("{\"ok\": true, \"verdict\": \"%s\"}\n", verdict(denied));
        return 0;
    }

    char *text = NULL;
    size_t capacity = 0;
    ssize_t bytes = getdelim(&text, &capacity, '\0', stdin);
    if (ferror(stdin) || !feof(stdin))
        errx(1, "expected UTF-8 fixture input");
    if (bytes < 0)
        text = "";
    if (argument(argv + 1, "scan-prompt")) {
        record("prompt-scanned.jsonl", text, NULL);
        if (!strcmp(mode, "submit-error"))
            return 7;
        int denied = !strcmp(mode, "submit-deny");
        const char *space = " \t\n\r\v\f";
        text += strspn(text, space);
        size_t length = strlen(text);
        while (length && strchr(space, text[length - 1]))
            length--;
        printf("{\"schema_version\": \"1.0\", \"ok\": %s, \"verdict\": \"%s\", "
               "\"input_truncated\": false, \"input_bytes_scanned\": %zu, \"degraded\": false, "
               "\"layers_failed\": [], \"layer_results\": [{\"layer\": \"rule_engine\"}]}\n",
               denied ? "false" : "true", verdict(denied), length);
        return 0;
    }

    const char *source = argument(argv + 1, "--source");
    if (!argument(argv + 1, "scan-pii") || !source)
        errx(1, "unexpected scanner command");
    record("scanner-node-options.jsonl", getenv("NODE_OPTIONS"), NULL);
    record("pii-scanned.jsonl", text, source);
    if ((!strcmp(mode, "pii-backend-error") || !strcmp(mode, "final-pii-error")) &&
        !strcmp(source, "tool_output"))
        return 7;
    int risk = strstr(text, SECRET) != NULL;
    printf("{\"ok\": true, \"verdict\": \"%s\", \"summary\": {\"source\": ", verdict(risk));
    quote(stdout, source, 0);
    printf(", \"truncated\": false, \"bytes_scanned\": %zu, \"ruleset_id\": \"fixture\"}", strlen(text));
    if (risk && argument(argv + 1, "--redact-output")) {
        fputs(", \"redacted_text\": ", stdout);
        quote(stdout, text, 1);
    }
    puts("}");
    return 0;
}
