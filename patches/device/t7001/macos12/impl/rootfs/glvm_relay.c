/* OpenGL 走 GPU：iPadOS 的 MTLCompiler 按 iOS 路径 /System/Library/Frameworks/OpenGLES.framework/libGLVMPlugin.dylib 加载
 * GL 着色器插件（把 GL 程序转成 AIR）。本库放在这个路径上，加载真正的插件（iPadOS 的 libGLVMPlugin，ipados.py 放进
 * GPUCompiler.framework/iOS），并做三件事：
 *
 * 1. 补 oglCodeGenServiceGenerateIRWithPluginData / …AndPluginReturnData：macOS 的 OpenGL（AppleMetalOpenGLRenderer）是桌面 GL，
 *    MTLCompiler 对桌面 GL 不检查就调这两个（iOS 插件只服务 GLES，没有）。pluginData 是固定功能状态（约 128 字节，几乎全 0），
 *    这里不用，直接走 GenerateIR。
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

static pthread_once_t loaded = PTHREAD_ONCE_INIT;

/* LLVM C API 先在插件句柄上找（插件自己及其依赖，即它链接的那份 libLLVM），找不到再退回 RTLD_DEFAULT */
static void *llvm_symbol(void *handle, const char *name)
{
    void *symbol = dlsym(handle, name);
    return symbol ? symbol : dlsym(RTLD_DEFAULT, name);
}

/* 只经 pthread_once 调用：全部查完再一起发布，其他线程从 pthread_once 返回后看到的是完整的一组指针；
 * dlopen 失败时全部保持 NULL（各入口都判空），也不再重试 */
static void load_once(void)
{
    void *handle = dlopen(PLUGIN, RTLD_NOW | RTLD_LOCAL);

    if (!handle)
        return;
    plugin_init = dlsym(handle, "oglCodeGenServiceInitialize");
    plugin_term = dlsym(handle, "oglCodeGenServiceTerminate");
    plugin_generate = (generate_fn)dlsym(handle, "oglCodeGenServiceGenerateIR");
    print_module = llvm_symbol(handle, "LLVMPrintModuleToString");
    dispose_message = llvm_symbol(handle, "LLVMDisposeMessage");
    memory_buffer = llvm_symbol(handle, "LLVMCreateMemoryBufferWithMemoryRangeCopy");
    parse_ir = llvm_symbol(handle, "LLVMParseIRInContext");
    dispose_module = llvm_symbol(handle, "LLVMDisposeModule");
    plugin = handle;
}

static void load(void)
{
    pthread_once(&loaded, load_once);
}

static void put(char **out, const char *s, size_t n)
{
    memcpy(*out, s, n);
    *out += n;
}

/* 参数元数据行：!N = !{i32 K, !"air.buffer"|!"air.texture"|!"air.sampler", …, !"air.location_index", i32 L, …}，补 air.arg_name */
static void name_argument(const char *line, size_t n, char stage, char **out)
{
    const char *kind = NULL, *end, *index, *digit;
    char name[64], add[96];
    int location = 0, len;

    if (n < 4 || line[0] != '!' || memmem(line, n, "air.arg_name", 12)) {
        put(out, line, n);
        return;
    }
    if (memmem(line, n, "!\"air.buffer\"", 13))
        kind = "buffer";
    else if (memmem(line, n, "!\"air.texture\"", 14))
        kind = "tex";
    else if (memmem(line, n, "!\"air.sampler\"", 14))
        kind = "smp";
    index = memmem(line, n, "!\"air.location_index\", i32 ", 27);
    for (end = line + n; end > line && end[-1] != '}'; end--)
        ;
    if (!kind || !index || end == line) {
        put(out, line, n);
        return;
    }
    /* 行不以 NUL 结尾：只在本行范围内读十进制数字（上限防溢出），没有数字就不改 */
    for (digit = index + 27; digit < line + n && *digit >= '0' && *digit <= '9' && location < 100000; digit++)
        location = location * 10 + (*digit - '0');
    if (digit == index + 27) {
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
        snprintf(name, sizeof name, "%cs_%s_%d", stage, kind, location);
    }
    put(out, line, (size_t)(end - 1 - line));
    len = snprintf(add, sizeof add, ", !\"air.arg_name\", !\"%s\"", name);
    put(out, add, (size_t)len);
    put(out, end - 1, (size_t)(line + n - (end - 1)));
}

static void *adapt(void *context, void *module)
{
    char *text, *out, *o, *line, *lo, *error = NULL, stage;
    void *buffer, *fresh = NULL;
    size_t length;

    if (!module || !print_module || !parse_ir || !memory_buffer)
        return module;
    text = print_module(module);
    length = strlen(text);
    stage = strstr(text, "!air.fragment") ? 'f' : 'v';
    out = malloc(length * 2 + 4096);
    o = out;
    for (const char *p = text; *p;) {
        const char *newline = strchr(p, '\n');
        size_t n = newline ? (size_t)(newline - p) : strlen(p);
        line = malloc(n * 2 + 64);
        lo = line;
        for (size_t i = 0; i < n;) {                          /* @"#main" → @__main */
            if (i + 8 <= n && !memcmp(p + i, "@\"#main\"", 8)) {
                put(&lo, "@__main", 7);
                i += 8;
            } else {
                *lo++ = p[i++];
            }
        }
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

/* 已知限制：plugin_data（桌面 GL 的固定功能状态，约 128 字节，实测几乎全 0）被丢弃，只按 GLSL 源生成 IR。iOS 插件没有接收它的
 * 入口，这里也不解释它的内容；凡是需要把这些状态编进着色器的程序都可能渲染不对（未在机上验证哪些会受影响）。
 * WithPluginDataAndPluginReturnData 同理，return_data 总是空。 */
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
