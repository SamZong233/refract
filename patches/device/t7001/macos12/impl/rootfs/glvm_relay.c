/* OpenGL 走 GPU：iPadOS 的 MTLCompiler 按 iOS 路径 /System/Library/Frameworks/OpenGLES.framework/libGLVMPlugin.dylib 加载
 * GL 着色器插件（把 GL 程序转成 AIR）。本库放在这个路径上，加载真正的插件（iPadOS 的 libGLVMPlugin，ipados.py 放进
 * GPUCompiler.framework/iOS），并做三件事：
 *
 * 1. 补 oglCodeGenServiceGenerateIRWithPluginData / …AndPluginReturnData：macOS 的 OpenGL（AppleMetalOpenGLRenderer）是桌面 GL，
 *    MTLCompiler 对桌面 GL 不检查就调这两个（iOS 插件只服务 GLES，没有）。pluginData 是固定功能状态（约 128 字节，几乎全 0），
 *    iOS 插件没有接收它的入口，这里只能丢掉，直接走 GenerateIR。已知限制：依赖这份状态的固定管线功能（alpha test、
 *    用户裁剪面、point sprite、flat shading 等）可能画得不对；GLSL 程序与已测的场景不受影响。
 * 2. 入口函数：iOS 插件命名为 "#main"（GLES），macOS 的 OpenGL 按 "__main" 找。
 * 3. 参数名：AppleMetalOpenGLRenderer 按反射里的名字决定绑定什么——下标 0 的 uniform 缓冲叫 vs_/fs_uniform_buffer，纹理
 *    vs_/fs_tex_N，采样器 vs_/fs_smp_N（与 Apple Silicon 上实测的反射一致）。iOS 插件不给名字，渲染器就不送 uniform，
 *    GPU 读未绑定的缓冲，命令缓冲报 Invalid Resource。
 * 2、3 用 LLVM C API 打印模块、改文本、在同一 LLVMContext 里重新解析（iPadOS libLLVM 没导出改 MDNode 操作数的 C 接口）；
 * 解析失败就原样返回插件的模块。
 */
#include <dlfcn.h>
#include <pthread.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define PLUGIN "/System/Library/PrivateFrameworks/GPUCompiler.framework/iOS/libGLVMPlugin.dylib"

typedef void *(*generate_fn)(void *, const void *, size_t);
static void *plugin;
static void (*plugin_init)(void);
static void (*plugin_term)(void);
static generate_fn plugin_generate;
static char *(*print_module)(void *);
static void (*dispose_message)(char *);
static void *(*memory_buffer)(const char *, size_t, const char *);
static int (*parse_ir)(void *, void *, void **, char **);
static void (*dispose_module)(void *);

static void load_once(void)
{
    void *handle = dlopen(PLUGIN, RTLD_NOW | RTLD_LOCAL);
    if (!handle)
        return;
    plugin_init = dlsym(handle, "oglCodeGenServiceInitialize");
    plugin_term = dlsym(handle, "oglCodeGenServiceTerminate");
    plugin_generate = (generate_fn)dlsym(handle, "oglCodeGenServiceGenerateIR");
    /* 用插件自己依赖的那份 libLLVM（按句柄查，只在插件及其依赖里找；进程里可能还有别的 libLLVM） */
    print_module = dlsym(handle, "LLVMPrintModuleToString");
    dispose_message = dlsym(handle, "LLVMDisposeMessage");
    memory_buffer = dlsym(handle, "LLVMCreateMemoryBufferWithMemoryRangeCopy");
    parse_ir = dlsym(handle, "LLVMParseIRInContext");
    dispose_module = dlsym(handle, "LLVMDisposeModule");
    plugin = handle;                         /* 最后设：其他线程看到 plugin 时函数指针都已就绪 */
}

static void load(void)
{
    static pthread_once_t once = PTHREAD_ONCE_INIT;
    pthread_once(&once, load_once);          /* 多个线程同时编译着色器时只加载一次 */
}

static void put(char **out, const char *s, size_t n)
{
    memcpy(*out, s, n);
    *out += n;
}

/* 在 [p, end) 处匹配字面量 lit，成功返回其后的位置，否则 NULL */
static const char *eat(const char *p, const char *end, const char *lit)
{
    size_t n = strlen(lit);
    return (size_t)(end - p) >= n && !memcmp(p, lit, n) ? p + n : NULL;
}

/* 至少一位十进制数字，返回其后的位置（value 非空时给出数值），否则 NULL */
static const char *eat_number(const char *p, const char *end, long *value)
{
    long v = 0;
    const char *start = p;
    while (p < end && *p >= '0' && *p <= '9' && p - start < 9)
        v = v * 10 + (*p++ - '0');
    if (p == start || (p < end && *p >= '0' && *p <= '9'))
        return NULL;
    if (value)
        *value = v;
    return p;
}

/* 行内是否有完整的元素 , !"<name>"（前面是逗号，后面是逗号或 }）：只认整个元素，不认前缀/子串 */
static const char *find_element(const char *line, const char *end, const char *name)
{
    char token[64];
    int len = snprintf(token, sizeof token, ", !\"%s\"", name);
    if (len <= 0 || (size_t)len >= sizeof token)
        return NULL;
    for (const char *p = line; (p = memmem(p, (size_t)(end - p), token, (size_t)len)); p++) {
        const char *after = p + len;
        if (after < end && (*after == ',' || *after == '}'))
            return after;
    }
    return NULL;
}

/* 参数元数据行：!N = !{i32 K, !"air.buffer"|!"air.texture"|!"air.sampler", …, !"air.location_index", i32 L, …}，补 air.arg_name。
 * 逐个记号核对：行首 !<数字> = !{i32 <数字>, 紧跟种类元素，结尾是 }；位置号是完整的十进制数。 */
static void name_argument(const char *line, size_t n, char stage, char **out)
{
    const char *end = line + n, *p, *kind = NULL, *index;
    char name[64], add[96];
    long location;
    int len;

    p = eat(line, end, "!");
    p = p ? eat_number(p, end, NULL) : NULL;
    p = p ? eat(p, end, " = !{i32 ") : NULL;
    p = p ? eat_number(p, end, NULL) : NULL;
    if (p && eat(p, end, ", !\"air.buffer\","))
        kind = "buffer";
    else if (p && eat(p, end, ", !\"air.texture\","))
        kind = "tex";
    else if (p && eat(p, end, ", !\"air.sampler\","))
        kind = "smp";
    if (!kind || end[-1] != '}' || find_element(line, end, "air.arg_name")) {
        put(out, line, n);
        return;
    }
    index = find_element(line, end, "air.location_index");
    index = index ? eat(index, end, ", i32 ") : NULL;
    if (!index || !eat_number(index, end, &location)) {
        put(out, line, n);
        return;
    }
    if (!strcmp(kind, "buffer")) {
        if (location != 0) {                                  /* 固定功能的状态缓冲（如 12）不改 */
            put(out, line, n);
            return;
        }
        snprintf(name, sizeof name, "%cs_uniform_buffer", stage);
    } else {
        snprintf(name, sizeof name, "%cs_%s_%ld", stage, kind, location);
    }
    put(out, line, n - 1);                                    /* 去掉结尾的 } */
    len = snprintf(add, sizeof add, ", !\"air.arg_name\", !\"%s\"}", name);
    put(out, add, (size_t)len);
}

/* 模块是否是片元着色器：命名元数据 !air.fragment 在行首定义 */
static int is_fragment(const char *text)
{
    return !strncmp(text, "!air.fragment = ", 16) || strstr(text, "\n!air.fragment = ") != NULL;
}

static void *adapt(void *context, void *module)
{
    char *text, *out, *o, *line, *lo, *error = NULL, stage;
    void *buffer, *fresh = NULL;
    size_t length;

    if (!module || !print_module || !parse_ir || !memory_buffer)
        return module;
    text = print_module(module);
    if (!text)
        return module;
    length = strlen(text);
    stage = is_fragment(text) ? 'f' : 'v';
    out = malloc(length * 2 + 4096);                          /* 每行最多加一个 arg_name（比行本身短） */
    if (!out) {
        if (dispose_message)
            dispose_message(text);
        return module;
    }
    o = out;
    for (const char *p = text; *p;) {
        const char *newline = strchr(p, '\n');
        size_t n = newline ? (size_t)(newline - p) : strlen(p);
        line = malloc(n + 1);                                 /* 只会变短：@"#main" → @__main */
        if (!line) {
            free(out);
            if (dispose_message)
                dispose_message(text);
            return module;
        }
        lo = line;
        for (size_t i = 0; i < n;) {                          /* @"#main" → @__main（整个带引号的名字，不认前缀） */
            if (i + 8 <= n && !memcmp(p + i, "@\"#main\"", 8)) {
                put(&lo, "@__main", 7);
                i += 8;
            } else {
                *lo++ = p[i++];
            }
        }
        if (lo > line)
            name_argument(line, (size_t)(lo - line), stage, &o);
        free(line);
        if (!newline)
            break;
        *o++ = '\n';
        p = newline + 1;
    }
    *o = 0;
    if (dispose_message)
        dispose_message(text);
    buffer = memory_buffer(out, (size_t)(o - out), "glvm-relay");   /* 解析会接管 buffer */
    free(out);
    if (!buffer)
        return module;
    if (parse_ir(context, buffer, &fresh, &error) || !fresh) {
        if (error && dispose_message)
            dispose_message(error);
        return module;
    }
    if (dispose_module)
        dispose_module(module);
    return fresh;
}

void oglCodeGenServiceInitialize(void)
{
    load();
    if (plugin_init)
        plugin_init();
}

void oglCodeGenServiceTerminate(void)
{
    load();
    if (plugin_term)
        plugin_term();
}

void *oglCodeGenServiceGenerateIR(void *context, const void *data, size_t size)
{
    load();
    return adapt(context, plugin_generate ? plugin_generate(context, data, size) : NULL);
}

void *oglCodeGenServiceGenerateIRWithPluginData(void *context, const void *data, size_t size, const void *plugin_data, size_t plugin_size)
{
    (void)plugin_data;
    (void)plugin_size;
    return oglCodeGenServiceGenerateIR(context, data, size);
}

void *oglCodeGenServiceGenerateIRWithPluginDataAndPluginReturnData(void *context, const void *data, size_t size, const void *plugin_data,
                                                                   size_t plugin_size, void **return_data, size_t *return_size)
{
    if (return_data)
        *return_data = NULL;
    if (return_size)
        *return_size = 0;
    return oglCodeGenServiceGenerateIRWithPluginData(context, data, size, plugin_data, plugin_size);
}
