// Read-only in-process probe for Anycubic Photon Workshop (Qt 6.10.2 x64).
// No Qt headers/import libs: only exported symbols and the documented Qt 6
// QObject/QMetaObject memory layouts are used.
//
// Pipe: \\.\pipe\pws_probe_<pid>
// Commands (one per line): ping | modules | tree | meta <index> | quit

#include <windows.h>
#include <tlhelp32.h>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <cwchar>
#include <cmath>
#include <string>
#include <vector>
#include <unordered_set>
#include <algorithm>
#include <sstream>
#include <locale>

static bool parse_double_locale(const std::string &text, double &out) {
    std::istringstream is(text);
    is.imbue(std::locale::classic());
    is >> out;
    return !is.fail();
}

static bool parse_float_locale(const std::string &text, float &out) {
    double d = 0;
    if (!parse_double_locale(text, d)) return false;
    out = (float)d;
    return true;
}

static HMODULE g_self = nullptr;
static volatile LONG g_stop = 0;
static HHOOK g_hook = nullptr;
static WNDPROC g_orig_wndproc = nullptr;
static HWND g_main_hwnd = nullptr;
static DWORD g_gui_tid = 0;

static std::string json_escape(const std::string &s)
{
    std::string o;
    o.reserve(s.size() + 8);
    for (unsigned char c : s) {
        switch (c) {
        case '"': o += "\\\""; break;
        case '\\': o += "\\\\"; break;
        case '\n': o += "\\n"; break;
        case '\r': o += "\\r"; break;
        case '\t': o += "\\t"; break;
        default:
            if (c < 0x20) {
                char b[8];
                std::snprintf(b, sizeof(b), "\\u%04x", (unsigned)c);
                o += b;
            } else {
                o += (char)c;
            }
        }
    }
    return o;
}

static std::string jstr(const std::string &s)
{
    return std::string("\"") + json_escape(s) + "\"";
}

static std::string hexval(unsigned long long v)
{
    char b[32];
    std::snprintf(b, sizeof(b), "0x%llx", v);
    return std::string(b);
}

static std::string wide_to_utf8(const wchar_t *w)
{
    char buf[4096] = {};
    WideCharToMultiByte(CP_UTF8, 0, w, -1, buf, sizeof(buf), nullptr, nullptr);
    return std::string(buf);
}

static bool readable_memory(const void *p, size_t n)
{
    if (!p || n == 0) return false;
    MEMORY_BASIC_INFORMATION mbi;
    if (!VirtualQuery(p, &mbi, sizeof(mbi))) return false;
    if (mbi.State != MEM_COMMIT) return false;
    DWORD prot = mbi.Protect & 0xff;
    if (prot == PAGE_NOACCESS || prot == PAGE_GUARD) return false;
    uintptr_t end = (uintptr_t)p + n;
    uintptr_t region_end = (uintptr_t)mbi.BaseAddress + mbi.RegionSize;
    return end >= (uintptr_t)p && end <= region_end;
}

static void *g_bp_target = nullptr;
static unsigned char g_bp_orig = 0;
static volatile LONG g_bp_hit = 0;
static unsigned long long g_bp_rcx = 0, g_bp_rdx = 0, g_bp_r8 = 0, g_bp_r9 = 0, g_bp_rsp = 0;
static unsigned long long g_bp_ret = 0;
static unsigned char g_bp_stack[0x100] = {};
static size_t g_bp_stack_n = 0;
static unsigned char g_bp_arg[0x400] = {};
static unsigned char g_bp_gz[0x398] = {};
static unsigned char g_bp_ctl[0x800] = {};
static size_t g_bp_arg_n = 0, g_bp_gz_n = 0, g_bp_ctl_n = 0;
static unsigned char g_bp_block[0x100] = {};
static unsigned char g_bp_params[0x100] = {};
static unsigned char g_bp_other[0x100] = {};
static size_t g_bp_block_n = 0, g_bp_params_n = 0, g_bp_other_n = 0;
static unsigned long long g_bp_xmm3 = 0;
static PVOID g_bp_veh = nullptr;

// Diagnostic only: write a minidump when the host process hits a fatal
// exception.  PWS 4.3.0 silently exits with 0xC0000005 during a failed
// Punch worker run and Windows' own LocalDumps policy is not applied to it.
struct CrashMinidumpExceptionInfo {
    DWORD ThreadId;
    PEXCEPTION_POINTERS ExceptionPointers;
    BOOL ClientPointers;
};

static LONG CALLBACK crash_dump_veh(PEXCEPTION_POINTERS ep)
{
    if (!ep || !ep->ExceptionRecord) return EXCEPTION_CONTINUE_SEARCH;
    DWORD code = ep->ExceptionRecord->ExceptionCode;
    if (code != 0xC0000005 && code != 0xC0000409 &&
        code != 0xC00000FD && code != 0xC000001D)
        return EXCEPTION_CONTINUE_SEARCH;
    static volatile LONG entered = 0;
    if (InterlockedCompareExchange(&entered, 1, 0) != 0)
        return EXCEPTION_CONTINUE_SEARCH;

    wchar_t dll_path[1024] = {};
    DWORD n = GetModuleFileNameW(g_self, dll_path, 1024);
    if (!n || n >= 1024) return EXCEPTION_CONTINUE_SEARCH;
    wchar_t *slash = std::wcsrchr(dll_path, L'\\');
    if (!slash) return EXCEPTION_CONTINUE_SEARCH;
    slash[1] = 0;
    DWORD pid = GetCurrentProcessId();
    wchar_t dump_path[1280] = {};
    std::swprintf(dump_path, 1280,
                  L"%s..\\..\\out\\crashdumps\\pws_crash_%lu.dmp", dll_path, pid);
    wchar_t log_path[1280] = {};
    std::swprintf(log_path, 1280,
                  L"%s..\\..\\out\\crashdumps\\pws_crash_%lu.txt", dll_path, pid);

    HMODULE dbg = LoadLibraryW(L"dbghelp.dll");
    typedef BOOL (WINAPI *MiniDumpWriteDumpFn)(
        HANDLE, DWORD, HANDLE, int, PVOID, PVOID, PVOID);
    MiniDumpWriteDumpFn write_dump = dbg
        ? (MiniDumpWriteDumpFn)GetProcAddress(dbg, "MiniDumpWriteDump") : nullptr;
    HANDLE dump_file = CreateFileW(dump_path, GENERIC_READ | GENERIC_WRITE, 0, nullptr,
                                   CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
    BOOL dump_ok = FALSE;
    DWORD dump_err = 0;
    if (dump_file != INVALID_HANDLE_VALUE && write_dump) {
        CrashMinidumpExceptionInfo info;
        info.ThreadId = GetCurrentThreadId();
        info.ExceptionPointers = ep;
        info.ClientPointers = FALSE;
        dump_ok = write_dump(GetCurrentProcess(), pid, dump_file,
                             0x2 /* MiniDumpWithFullMemory */,
                             &info, nullptr, nullptr);
        dump_err = GetLastError();
        CloseHandle(dump_file);
    }

    HANDLE log_file = CreateFileW(log_path, GENERIC_WRITE, 0, nullptr,
                                  CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (log_file != INVALID_HANDLE_VALUE) {
        CONTEXT *c = ep->ContextRecord;
        char buf[16384];
        int len = std::snprintf(
            buf, sizeof(buf),
            "pid=%lu tid=%lu code=0x%08lx address=%p dump_ok=%d "
            "dump_error=%lu dbghelp=%p write_dump=%p\r\n"
            "rip=0x%llx rsp=0x%llx rbp=0x%llx rax=0x%llx rbx=0x%llx "
            "rcx=0x%llx rdx=0x%llx rsi=0x%llx rdi=0x%llx "
            "r8=0x%llx r9=0x%llx r10=0x%llx r11=0x%llx "
            "r12=0x%llx r13=0x%llx r14=0x%llx r15=0x%llx\r\n",
            pid, GetCurrentThreadId(), code, ep->ExceptionRecord->ExceptionAddress,
            dump_ok ? 1 : 0, dump_err, (void *)dbg, (void *)write_dump,
            (unsigned long long)c->Rip, (unsigned long long)c->Rsp,
            (unsigned long long)c->Rbp, (unsigned long long)c->Rax,
            (unsigned long long)c->Rbx, (unsigned long long)c->Rcx,
            (unsigned long long)c->Rdx, (unsigned long long)c->Rsi,
            (unsigned long long)c->Rdi, (unsigned long long)c->R8,
            (unsigned long long)c->R9, (unsigned long long)c->R10,
            (unsigned long long)c->R11, (unsigned long long)c->R12,
            (unsigned long long)c->R13, (unsigned long long)c->R14,
            (unsigned long long)c->R15);
        if (len > 0) {
            DWORD written = 0;
            WriteFile(log_file, buf, (DWORD)len, &written, nullptr);
        }
        unsigned long long *stack = (unsigned long long *)(uintptr_t)c->Rsp;
        for (int i = 0; i < 64; ++i) {
            if (!readable_memory(stack + i, sizeof(unsigned long long))) break;
            int s = std::snprintf(buf, sizeof(buf), "stack[%02d]=0x%016llx\r\n",
                                  i, stack[i]);
            DWORD written = 0;
            if (s > 0) WriteFile(log_file, buf, (DWORD)s, &written, nullptr);
        }
        if (InterlockedCompareExchange(&g_bp_hit, 0, 0)) {
            int s = std::snprintf(
                buf, sizeof(buf),
                "hook_hit=1 rcx=0x%llx rdx=0x%llx r8=0x%llx r9=0x%llx "
                "arg_n=%zu\r\n",
                g_bp_rcx, g_bp_rdx, g_bp_r8, g_bp_r9, g_bp_arg_n);
            DWORD written = 0;
            if (s > 0) WriteFile(log_file, buf, (DWORD)s, &written, nullptr);
            static const char hex[] = "0123456789abcdef";
            std::string arg_hex;
            for (size_t i = 0; i < g_bp_arg_n && i < 0x400; ++i) {
                arg_hex.push_back(hex[g_bp_arg[i] >> 4]);
                arg_hex.push_back(hex[g_bp_arg[i] & 15]);
            }
            std::string line = "hook_arg=" + arg_hex + "\r\n";
            WriteFile(log_file, line.data(), (DWORD)line.size(), &written, nullptr);
            size_t text_len = 0;
            while (text_len < g_bp_arg_n && text_len < 0x400 &&
                   g_bp_arg[text_len] != 0)
                ++text_len;
            std::string text((const char *)g_bp_arg, text_len);
            line = "hook_arg_text=" + text + "\r\n";
            WriteFile(log_file, line.data(), (DWORD)line.size(), &written, nullptr);
        }
        HANDLE snap = CreateToolhelp32Snapshot(TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, pid);
        if (snap != INVALID_HANDLE_VALUE) {
            MODULEENTRY32W me;
            me.dwSize = sizeof(me);
            if (Module32FirstW(snap, &me)) {
                do {
                    char name[1024] = {};
                    WideCharToMultiByte(CP_UTF8, 0, me.szModule, -1,
                                        name, sizeof(name), nullptr, nullptr);
                    int s = std::snprintf(
                        buf, sizeof(buf),
                        "module base=0x%llx size=0x%lx name=%s\r\n",
                        (unsigned long long)(uintptr_t)me.modBaseAddr,
                        (unsigned long)me.modBaseSize, name);
                    DWORD written = 0;
                    if (s > 0) WriteFile(log_file, buf, (DWORD)s, &written, nullptr);
                } while (Module32NextW(snap, &me));
            }
            CloseHandle(snap);
        }
        CloseHandle(log_file);
    }
    return EXCEPTION_CONTINUE_SEARCH;
}

static void bp_snapshot(const void *src, unsigned char *dst, size_t n, size_t *out_n)
{
    *out_n = 0;
    if (src && readable_memory(src, n)) {
        std::memcpy(dst, src, n);
        *out_n = n;
    }
}

static LONG CALLBACK bp_veh(PEXCEPTION_POINTERS ep)
{
    if (!g_bp_target) return EXCEPTION_CONTINUE_SEARCH;
    if (ep->ExceptionRecord->ExceptionCode != EXCEPTION_BREAKPOINT) return EXCEPTION_CONTINUE_SEARCH;
    if ((uintptr_t)ep->ExceptionRecord->ExceptionAddress != (uintptr_t)g_bp_target) return EXCEPTION_CONTINUE_SEARCH;
    CONTEXT *c = ep->ContextRecord;
    g_bp_rcx = (unsigned long long)c->Rcx;
    g_bp_rdx = (unsigned long long)c->Rdx;
    g_bp_r8 = (unsigned long long)c->R8;
    g_bp_r9 = (unsigned long long)c->R9;
    g_bp_rsp = (unsigned long long)c->Rsp;
    g_bp_xmm3 = (unsigned long long)c->Xmm3.Low;
    if (readable_memory((void *)(uintptr_t)c->Rsp, 8)) {
        std::memcpy(&g_bp_ret, (void *)(uintptr_t)c->Rsp, 8);
        bp_snapshot((void *)(uintptr_t)c->Rsp, g_bp_stack, sizeof(g_bp_stack), &g_bp_stack_n);
    }
    // Snapshot the PerforationParas pointer argument immediately at entry.
    bp_snapshot((void *)(uintptr_t)c->Rdx, g_bp_arg, sizeof(g_bp_arg), &g_bp_arg_n);
    // Follow the native PerforationParas chain at entry: wrapper+0x28 ->
    // block, block+0x28 -> params, block+0x30 -> other (keep/type state).
    g_bp_block_n = g_bp_params_n = g_bp_other_n = 0;
    if (g_bp_arg_n >= 0x30) {
        void *block = nullptr;
        std::memcpy(&block, g_bp_arg + 0x28, sizeof(block));
        if (block && readable_memory(block, 0x38)) {
            bp_snapshot(block, g_bp_block, sizeof(g_bp_block), &g_bp_block_n);
            void *params = nullptr, *other = nullptr;
            std::memcpy(&params, (unsigned char *)block + 0x28, sizeof(params));
            std::memcpy(&other, (unsigned char *)block + 0x30, sizeof(other));
            bp_snapshot(params, g_bp_params, sizeof(g_bp_params), &g_bp_params_n);
            bp_snapshot(other, g_bp_other, sizeof(g_bp_other), &g_bp_other_n);
        }
    }
    HMODULE mw = GetModuleHandleA("mainwindow.dll");
    if (mw) {
        unsigned char *base = (unsigned char *)mw;
        void *gz = nullptr, *ctl = nullptr;
        std::memcpy(&gz, base + 0x3b61898, sizeof(gz));
        std::memcpy(&ctl, base + 0x3b62560, sizeof(ctl));
        bp_snapshot(gz, g_bp_gz, sizeof(g_bp_gz), &g_bp_gz_n);
        bp_snapshot(ctl, g_bp_ctl, sizeof(g_bp_ctl), &g_bp_ctl_n);
    }
    DWORD old = 0;
    if (VirtualProtect(g_bp_target, 1, PAGE_EXECUTE_READWRITE, &old)) {
        *(unsigned char *)g_bp_target = g_bp_orig;
        FlushInstructionCache(GetCurrentProcess(), g_bp_target, 1);
        VirtualProtect(g_bp_target, 1, old, &old);
    }
    // Re-execute the original first instruction at the function entry.
    c->Rip = (DWORD64)(uintptr_t)g_bp_target;
    InterlockedExchange(&g_bp_hit, 1);
    return EXCEPTION_CONTINUE_EXECUTION;
}

static std::string hex_blob(const unsigned char *p, size_t n)
{
    static const char *h = "0123456789abcdef";
    std::string s;
    s.reserve(n * 2);
    for (size_t i = 0; i < n; ++i) {
        s.push_back(h[p[i] >> 4]);
        s.push_back(h[p[i] & 15]);
    }
    return s;
}

static void *resolve(const char *module, const char *name)
{
    HMODULE h = GetModuleHandleA(module);
    if (!h) return nullptr;
    return (void *)GetProcAddress(h, name);
}

struct QListLite {
    void *d = nullptr;
    void *ptr = nullptr;
    long long size = 0;
};

struct QStringLite {
    void *d = nullptr;
    void *ptr = nullptr;
    long long size = 0;
};

struct QStringListLite {
    void *d = nullptr;
    void *ptr = nullptr;
    long long size = 0;
};

static QStringLite make_qstring_utf8(const std::string &s)
{
    typedef void (*FromUtf8Fn)(QStringLite *, const char *, long long);
    FromUtf8Fn fn = (FromUtf8Fn)resolve("Qt6Core.dll", "?fromUtf8@QString@@SA?AV1@PEBD_J@Z");
    QStringLite out;
    if (fn) fn(&out, s.data(), (long long)s.size());
    return out;
}

static QStringListLite make_qstringlist_one(const std::string &s)
{
    typedef void *(*ArrayAllocFn)(void **, long long, long long, long long, int);
    ArrayAllocFn alloc = (ArrayAllocFn)resolve(
        "Qt6Core.dll", "?allocate@QArrayData@@SAPEAXPEAPEAU1@_J11W4AllocationOption@1@@Z");
    QStringListLite out;
    if (!alloc) return out;
    void *header = nullptr;
    void *data = alloc(&header, (long long)sizeof(QStringLite), 8, 1, 0);
    if (!header || !data) return out;
    QStringLite qs = make_qstring_utf8(s);
    std::memcpy(data, &qs, sizeof(qs));
    out.d = header;
    out.ptr = data;
    out.size = 1;
    return out;
}

static std::string utf16_to_utf8(const void *p, long long n)
{
    if (!p || n <= 0 || n > 32768) return "";
    int need = WideCharToMultiByte(CP_UTF8, 0, (const wchar_t *)p, (int)n, nullptr, 0, nullptr, nullptr);
    if (need <= 0) return "";
    std::string out((size_t)need, '\0');
    WideCharToMultiByte(CP_UTF8, 0, (const wchar_t *)p, (int)n, &out[0], need, nullptr, nullptr);
    return out;
}

static std::string g_jsonDebug;

static bool qvariant_to_json(const void *qv, std::string &out)
{
    typedef void (*FromVariantFn)(void *, const void *);
    typedef void (*ToJsonFn)(QListLite *, const void *, int);
    FromVariantFn fromVariant = (FromVariantFn)resolve(
        "Qt6Core.dll", "?fromVariant@QJsonDocument@@SA?AV1@AEBVQVariant@@@Z");
    ToJsonFn toJson = (ToJsonFn)resolve(
        "Qt6Core.dll", "?toJson@QJsonDocument@@QEBA?AVQByteArray@@W4JsonFormat@1@@Z");
    if (!fromVariant || !toJson) {
        g_jsonDebug = "missing fromVariant=" + std::string(fromVariant ? "1" : "0") +
                      " toJson=" + std::string(toJson ? "1" : "0");
        return false;
    }
    alignas(16) unsigned char doc[64] = {};
    fromVariant(doc, qv);
    unsigned long long docWord = 0;
    std::memcpy(&docWord, doc, 8);
    QListLite ba;
    typedef void (*ToJsonAltFn)(const void *, void *, int);
    ToJsonAltFn toJsonAlt = (ToJsonAltFn)resolve(
        "Qt6Core.dll", "?toJson@QJsonDocument@@QEBA?AVQByteArray@@W4JsonFormat@1@@Z");
    if (toJsonAlt) toJsonAlt(doc, &ba, 1 /* Compact */);
    else toJson(&ba, doc, 1 /* Compact */);
    typedef long long (*ByteArraySizeFn)(const void *);
    typedef const char *(*ByteArrayDataFn)(const void *);
    ByteArraySizeFn baSize = (ByteArraySizeFn)resolve(
        "Qt6Core.dll", "?size@QByteArray@@QEBA_JXZ");
    ByteArrayDataFn baData = (ByteArrayDataFn)resolve(
        "Qt6Core.dll", "?constData@QByteArray@@QEBAPEBDXZ");
    const char *realPtr = baData ? baData(&ba) : (const char *)ba.ptr;
    long long realSize = baSize ? baSize(&ba) : ba.size;
    g_jsonDebug = "doc=" + hexval(docWord) +
                  " ba ptr=" + hexval((unsigned long long)realPtr) + " size=" + std::to_string(realSize);
    if (!realPtr || realSize < 0 || realSize > (1LL << 24) ||
        !readable_memory(realPtr, (size_t)realSize)) {
        return false;
    }
    out.assign(realPtr, (size_t)realSize);
    return true;
}

static bool qvariant_from_list(void *out, const void *list)
{
    typedef void (*CtorFn)(void *, const void *);
    CtorFn fn = (CtorFn)resolve(
        "Qt6Core.dll", "??0QVariant@@QEAA@AEBV?$QList@VQVariant@@@@@Z");
    if (!fn) return false;
    fn(out, list);
    return true;
}

static bool qvariant_from_map(void *out, const void *map)
{
    typedef void (*CtorFn)(void *, const void *);
    CtorFn fn = (CtorFn)resolve(
        "Qt6Core.dll", "??0QVariant@@QEAA@AEBV?$QMap@VQString@@VQVariant@@@@@Z");
    if (!fn) return false;
    fn(out, map);
    return true;
}

static bool make_qvariant_qstringlist(void *out, const QStringListLite &list)
{
    typedef void (*QVariantCtorFn)(void *, const void *);
    QVariantCtorFn fn = (QVariantCtorFn)resolve(
        "Qt6Core.dll", "??0QVariant@@QEAA@AEBV?$QList@VQString@@@@@Z");
    if (!fn) return false;
    fn(out, &list);
    return true;
}

static QListLite make_qlist_int(const std::vector<int> &vals)
{
    typedef void *(*ArrayAllocFn)(void **, long long, long long, long long, int);
    ArrayAllocFn alloc = (ArrayAllocFn)resolve(
        "Qt6Core.dll", "?allocate@QArrayData@@SAPEAXPEAPEAU1@_J11W4AllocationOption@1@@Z");
    QListLite out;
    if (!alloc) return out;
    void *header = nullptr;
    void *data = alloc(&header, 4, 4, (long long)vals.size(), 0);
    if (!header || !data) return out;
    if (!vals.empty()) std::memcpy(data, vals.data(), vals.size() * sizeof(int));
    out.d = header;
    out.ptr = data;
    out.size = (long long)vals.size();
    return out;
}

// QMetaObjectPrivate: int revision; int className;
// int classInfoCount, classInfoData; int methodCount, methodData;
// int propertyCount, propertyData; int enumeratorCount, enumeratorData;
// int constructorCount, constructorData; int flags; int signalCount;
struct QMetaPriv {
    int32_t revision, className;
    int32_t classInfoCount, classInfoData;
    int32_t methodCount, methodData;
    int32_t propertyCount, propertyData;
    int32_t enumeratorCount, enumeratorData;
    int32_t constructorCount, constructorData;
    int32_t flags, signalCount;
};

static bool parse_meta(const void *meta, const uint32_t *&sd, const uint32_t *&data,
                       QMetaPriv &p, int &dataOff)
{
    if (!meta || !readable_memory(meta, 32)) return false;
    const unsigned char *base = (const unsigned char *)meta;
    // SuperData is one pointer normally, two (direct + indirect getter) when Qt was
    // built with QT_NO_DATA_RELOCATION. Try both layouts.
    for (int off : {24, 16}) {
        const uint32_t *cand_sd = *(const uint32_t *const *)(base + off - 8);
        const uint32_t *cand_data = *(const uint32_t *const *)(base + off);
        if (!readable_memory(cand_sd, 16) || !readable_memory(cand_data, sizeof(QMetaPriv))) continue;
        QMetaPriv q;
        std::memcpy(&q, cand_data, sizeof(q));
        if (q.revision >= 7 && q.revision <= 20 && q.methodCount >= 0 && q.methodCount <= 5000 &&
            q.propertyCount >= 0 && q.propertyCount <= 2000) {
            sd = cand_sd;
            data = cand_data;
            p = q;
            dataOff = off;
            return true;
        }
    }
    return false;
}

static const void *super_meta(const void *meta, int dataOff)
{
    if (!meta) return nullptr;
    const void *direct = *(const void *const *)meta;
    if (dataOff == 24) {
        // QT_NO_DATA_RELOCATION build: SuperData has direct at +0 and a getter at +8.
        // Qt's own moc output may leave direct null and resolve the superclass lazily.
        void *getter = *(void *const *)((const char *)meta + 8);
        if (getter) {
            typedef const void *(*SuperGetter)();
            return ((SuperGetter)getter)();
        }
    }
    return direct;
}

typedef void *(*CoreInstanceFn)();
typedef const QListLite *(*ChildrenFn)(const void *);
typedef const void *(*MetaObjectFn)(const void *);
typedef const char *(*ClassNameFn)(const void *);
typedef void (*TopLevelWindowsFn)(QListLite *);

struct QtApi {
    CoreInstanceFn instance = nullptr;
    ChildrenFn children = nullptr;
    MetaObjectFn metaObject = nullptr;
    ClassNameFn className = nullptr;
    TopLevelWindowsFn topLevelWindows = nullptr;
    bool ok = false;
};

static QtApi qt_api()
{
    QtApi a;
    a.instance = (CoreInstanceFn)resolve("Qt6Core.dll", "?instance@QCoreApplication@@SAPEAV1@XZ");
    a.children = (ChildrenFn)resolve("Qt6Core.dll", "?children@QObject@@QEBAAEBV?$QList@PEAVQObject@@@@XZ");
    a.metaObject = (MetaObjectFn)resolve("Qt6Core.dll", "?metaObject@QObject@@UEBAPEBUQMetaObject@@XZ");
    a.className = (ClassNameFn)resolve("Qt6Core.dll", "?className@QMetaObject@@QEBAPEBDXZ");
    a.topLevelWindows = (TopLevelWindowsFn)resolve(
        "Qt6Gui.dll", "?topLevelWindows@QGuiApplication@@SA?AV?$QList@PEAVQWindow@@@@XZ");
    a.ok = a.instance && a.children && a.metaObject && a.className;
    return a;
}

struct Node {
    void *ptr = nullptr;
    int parent = -1;
    int depth = 0;
    std::string cls;
};

static const void *virtual_meta(void *obj)
{
    if (!obj) return nullptr;
    void **vt = *(void ***)obj;
    if (!vt || !vt[0]) return nullptr;
    MetaObjectFn fn = (MetaObjectFn)vt[0]; // Q_OBJECT declares metaObject as the first virtual
    return fn(obj);
}

static std::string class_of(const QtApi &api, void *obj)
{
    if (!obj || !api.metaObject || !api.className) return "";
    const void *meta = virtual_meta(obj);
    if (!meta) return "";
    const char *s = api.className(meta);
    return s ? std::string(s) : std::string();
}

static bool build_tree(const QtApi &api, std::vector<Node> &nodes)
{
    if (!api.ok) return false;
    void *app = api.instance();
    if (!app) return false;
    std::unordered_set<void *> seen;
    std::vector<void *> roots;
    roots.push_back(app);
    if (api.topLevelWindows) {
        QListLite wins = {};
        api.topLevelWindows(&wins);
        if (wins.ptr && wins.size > 0 && wins.size < 1000) {
            void **wa = (void **)wins.ptr;
            for (long long j = 0; j < wins.size; ++j) {
                if (wa[j]) roots.push_back(wa[j]);
            }
        }
    }
    for (void *root : roots) {
        if (!root || seen.count(root)) continue;
        seen.insert(root);
        nodes.push_back({root, -1, 0, class_of(api, root)});
    }
    const size_t MAX_NODES = 16000;
    for (size_t i = 0; i < nodes.size() && nodes.size() < MAX_NODES; ++i) {
        if (nodes[i].depth >= 18) continue;
        const QListLite *list = api.children(nodes[i].ptr);
        if (!list || !list->ptr || list->size <= 0) continue;
        long long n = list->size;
        if (n > 4000) n = 4000;
        void **arr = (void **)list->ptr;
        for (long long j = 0; j < n && nodes.size() < MAX_NODES; ++j) {
            void *child = arr[j];
            if (!child || seen.count(child)) continue;
            seen.insert(child);
            nodes.push_back({child, (int)i, nodes[i].depth + 1, class_of(api, child)});
        }
    }
    return true;
}

static std::string modules_json()
{
    std::string out = "{\"ok\":true,\"pid\":" + std::to_string(GetCurrentProcessId()) + ",\"modules\":[";
    HANDLE snap = CreateToolhelp32Snapshot(TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, GetCurrentProcessId());
    if (snap == INVALID_HANDLE_VALUE) return "{\"ok\":false,\"error\":\"CreateToolhelp32Snapshot failed\"}";
    MODULEENTRY32W me;
    me.dwSize = sizeof(me);
    bool first = true;
    if (Module32FirstW(snap, &me)) {
        do {
            std::string narrow = wide_to_utf8(me.szExePath);
            if (!first) out += ",";
            first = false;
            char base[32], size[32];
            std::snprintf(base, sizeof(base), "0x%llx", (unsigned long long)(uintptr_t)me.modBaseAddr);
            std::snprintf(size, sizeof(size), "%lu", (unsigned long)me.modBaseSize);
            out += "{\"name\":" + jstr(wide_to_utf8(me.szModule)) +
                   ",\"path\":" + jstr(narrow) +
                   ",\"base\":\"" + base + "\",\"size\":" + size + "}";
        } while (Module32NextW(snap, &me));
    }
    CloseHandle(snap);
    out += "]}";
    return out;
}

static std::string tree_json(const QtApi &api, const std::vector<Node> &nodes)
{
    std::string out = "{\"ok\":true,\"count\":" + std::to_string(nodes.size()) + ",\"nodes\":[";
    for (size_t i = 0; i < nodes.size(); ++i) {
        if (i) out += ",";
        char addr[32];
        std::snprintf(addr, sizeof(addr), "0x%llx", (unsigned long long)(uintptr_t)nodes[i].ptr);
        out += "{\"id\":" + std::to_string(i) +
               ",\"parent\":" + std::to_string(nodes[i].parent) +
               ",\"depth\":" + std::to_string(nodes[i].depth) +
               ",\"address\":\"" + addr + "\",\"class\":" + jstr(nodes[i].cls) + "}";
    }
    out += "]}";
    return out;
}

static std::string meta_json(const QtApi &api, void *obj)
{
    if (!obj) return "{\"ok\":false,\"error\":\"bad object\"}";
    const void *meta = virtual_meta(obj);
    if (!meta) return "{\"ok\":false,\"error\":\"no metaObject\"}";
    QMetaPriv p;
    const uint32_t *sd = nullptr;
    const uint32_t *data = nullptr;
    int dataOff = 0;
    if (!parse_meta(meta, sd, data, p, dataOff))
        return "{\"ok\":false,\"error\":\"no valid meta layout\"}";
    int methodOffset = 0;
    const void *sm = super_meta(meta, dataOff); // superclass only, not this class
    for (int guard = 0; sm && guard < 64; ++guard) {
        const uint32_t *sup_sd = nullptr, *sup_data = nullptr;
        QMetaPriv sp;
        int sup_off = 0;
        if (!parse_meta(sm, sup_sd, sup_data, sp, sup_off)) break;
        methodOffset += sp.methodCount;
        sm = super_meta(sm, dataOff);
    }
    auto str = [&](uint32_t idx) -> std::string {
        uint32_t off = sd[2 * idx];
        uint32_t len = sd[2 * idx + 1];
        if (len > (1u << 20)) len = (1u << 20);
        return std::string((const char *)sd + off, len);
    };
    typedef const char *(*TypeNameFn)(int);
    static TypeNameFn metaTypeName = (TypeNameFn)resolve("Qt6Core.dll", "?typeName@QMetaType@@SAPEBDH@Z");
    auto type_name = [&](uint32_t typeInfo) -> std::string {
        if (typeInfo & 0x80000000u) return str(typeInfo & 0x7fffffffu);
        const char *tn = metaTypeName ? metaTypeName((int)typeInfo) : nullptr;
        return tn ? std::string(tn) : ("#" + std::to_string(typeInfo));
    };
    const char *cns = api.className(meta);
    std::string cls = cns ? std::string(cns) : str((uint32_t)p.className);
    std::string out = "{\"ok\":true,\"revision\":" + std::to_string(p.revision) +
                      ",\"methodOffset\":" + std::to_string(methodOffset) +
                      ",\"class\":" + jstr(cls) + ",\"methodCount\":" + std::to_string(p.methodCount) +
                      ",\"propertyCount\":" + std::to_string(p.propertyCount) + ",\"methods\":[";
    for (int i = 0; i < p.methodCount; ++i) {
        const uint32_t *m = data + p.methodData + i * 6;
        uint32_t nameIdx = m[0], argc = m[1], flags = m[4];
        uint32_t type = flags & 0x0c;
        const char *kind = type == 0x04 ? "signal" : type == 0x08 ? "slot" :
                           type == 0x0c ? "constructor" : "method";
        if (i) out += ",";
        std::string retType = type_name(data[m[2]]);
        out += "{\"name\":" + jstr(str(nameIdx)) + ",\"kind\":\"" + std::string(kind) +
               "\",\"index\":" + std::to_string(methodOffset + i) +
               ",\"argc\":" + std::to_string(argc) +
               ",\"returnType\":" + jstr(retType) + ",\"types\":[";
        for (uint32_t k = 0; k < argc && k < 16; ++k) {
            if (k) out += ",";
            out += jstr(type_name(data[m[2] + 1 + k]));
        }
        out += "]";
        out += ",\"paramNames\":[";
        for (uint32_t k = 0; k < argc && k < 16; ++k) {
            if (k) out += ",";
            uint32_t ni = data[m[2] + 1 + argc + k];
            out += jstr(str(ni));
        }
        out += "]";
        out += std::string(",\"public\":") + ((flags & 0x03) == 0x02 ? "true" : "false") +
               ",\"const\":" + ((flags & 0x100) ? "true" : "false") + "}";
    }
    out += "],\"properties\":[";
    for (int i = 0; i < p.propertyCount; ++i) {
        const uint32_t *pr = data + p.propertyData + i * 5;
        if (i) out += ",";
        uint32_t flags = pr[2];
        out += "{\"name\":" + jstr(str(pr[0])) +
               ",\"type\":" + jstr(type_name(pr[1])) +
               ",\"readable\":" + ((flags & 0x1) ? "true" : "false") +
               ",\"writable\":" + ((flags & 0x2) ? "true" : "false") + "}";
    }
    out += "]}";
    return out;
}

typedef int (*MetaCallFn)(void *, int, int, void **);
static MetaCallFn g_metacall = nullptr;

static constexpr UINT PROBE_GUI_MESSAGE = WM_APP + 0x51;
static constexpr LPARAM PROBE_GUI_MAGIC = 0x50575350;

struct CallTask {
    void *obj = nullptr;
    int methodIndex = 0;
    int callType = 0; // QMetaObject::Call: 0 InvokeMetaMethod, 1 ReadProperty
    void **argv = nullptr;
    long long result = 0;
    int callResult = 0;
    bool done = false;
    int rawMode = 0; // 1: bool fn(void*, int, void*, float, float), 2: bool fn(void*), 3: void* fn(void*), 4: void fn(void*, void*)
    void *rawFn = nullptr;
    void *rawA = nullptr;
    void *rawB = nullptr;
    long long rawI = 0;
    float rawX = 0.0f;
    float rawY = 0.0f;
};

static BOOL CALLBACK find_main_window(HWND h, LPARAM)
{
    DWORD pid = 0;
    GetWindowThreadProcessId(h, &pid);
    if (pid != GetCurrentProcessId() || !IsWindowVisible(h)) return TRUE;
    wchar_t title[512] = {}, cls[256] = {};
    GetWindowTextW(h, title, 512);
    GetClassNameW(h, cls, 256);
    if (std::wcsstr(title, L"AnycubicPhotonWorkshop") || std::wcsstr(cls, L"Qt")) {
        g_main_hwnd = h;
        return FALSE;
    }
    return TRUE;
}

static LRESULT CALLBACK probe_wndproc(HWND hwnd, UINT message, WPARAM wParam, LPARAM lParam)
{
    if (message == PROBE_GUI_MESSAGE && lParam == PROBE_GUI_MAGIC && wParam) {
        CallTask *task = (CallTask *)wParam;
        if (!task->done && task->methodIndex < 0) {
            task->result = (int)GetCurrentThreadId();
            task->done = true;
        } else if (!task->done && task->rawMode == 1) {
            typedef bool (*PickFn)(void *, int, void *, float, float);
            task->result = ((PickFn)task->rawFn)(task->rawA, (int)task->rawI,
                                                 task->rawB, task->rawX, task->rawY) ? 1 : 0;
            task->done = true;
        } else if (!task->done && task->rawMode == 2) {
            typedef bool (*ThisFn)(void *);
            task->result = ((ThisFn)task->rawFn)(task->rawA) ? 1 : 0;
            task->done = true;
        } else if (!task->done && task->rawMode == 3) {
            typedef void *(*PtrFn)(void *);
            task->result = (long long)(uintptr_t)((PtrFn)task->rawFn)(task->rawA);
            task->done = true;
        } else if (!task->done && task->rawMode == 4) {
            typedef void (*TwoPtrFn)(void *, void *);
            ((TwoPtrFn)task->rawFn)(task->rawA, task->rawB);
            task->done = true;
        } else if (!task->done && g_metacall) {
            task->result = 0;
            task->callResult = g_metacall(task->obj, task->callType,
                                           task->methodIndex, task->argv);
            task->done = true;
        }
        return 0;
    }
    if (g_orig_wndproc) return CallWindowProcW(g_orig_wndproc, hwnd, message, wParam, lParam);
    return DefWindowProcW(hwnd, message, wParam, lParam);
}

static bool ensure_gui_hook()
{
    if (g_orig_wndproc && g_main_hwnd && IsWindow(g_main_hwnd)) return true;
    g_main_hwnd = nullptr;
    EnumWindows(find_main_window, 0);
    if (!g_main_hwnd) return false;
    DWORD tid = GetWindowThreadProcessId(g_main_hwnd, nullptr);
    if (!tid) return false;
    g_gui_tid = tid;
    SetLastError(0);
    LONG_PTR old = SetWindowLongPtrW(g_main_hwnd, GWLP_WNDPROC, (LONG_PTR)probe_wndproc);
    if (!old && GetLastError() != 0) return false;
    g_orig_wndproc = (WNDPROC)old;
    return true;
}

static void release_gui_hook()
{
    if (g_orig_wndproc && g_main_hwnd && IsWindow(g_main_hwnd)) {
        SetWindowLongPtrW(g_main_hwnd, GWLP_WNDPROC, (LONG_PTR)g_orig_wndproc);
    }
    g_orig_wndproc = nullptr;
    g_hook = nullptr;
}

static bool gui_invoke(CallTask &task)
{
    if (!ensure_gui_hook()) return false;
    task.done = false;
    DWORD_PTR result = 0;
    LRESULT ok = SendMessageTimeoutW(g_main_hwnd, PROBE_GUI_MESSAGE,
                                     (WPARAM)&task, PROBE_GUI_MAGIC,
                                     SMTO_ABORTIFHUNG | SMTO_NORMAL, 5000, &result);
    return ok != 0 && task.done;
}

static bool find_method_abs(void *obj, const std::string &name, int argc,
                            int &absIndex, uint32_t &flagsOut)
{
    const void *meta = virtual_meta(obj);
    const uint32_t *sd = nullptr, *data = nullptr;
    QMetaPriv p;
    int dataOff = 0;
    if (!meta || !parse_meta(meta, sd, data, p, dataOff)) return false;
    int offset = 0;
    const void *sm = super_meta(meta, dataOff);
    for (int guard = 0; sm && guard < 64; ++guard) {
        const uint32_t *ssd = nullptr, *sdata = nullptr;
        QMetaPriv sp;
        int soff = 0;
        if (!parse_meta(sm, ssd, sdata, sp, soff)) break;
        offset += sp.methodCount;
        sm = super_meta(sm, dataOff);
    }
    for (int i = 0; i < p.methodCount; ++i) {
        const uint32_t *m = data + p.methodData + i * 6;
        uint32_t off = sd[2 * m[0]], len = sd[2 * m[0] + 1];
        if (len > (1u << 20)) continue;
        if ((int)m[1] == argc && std::string((const char *)sd + off, len) == name) {
            absIndex = offset + i;
            flagsOut = m[4];
            return true;
        }
    }
    return false;
}

static bool gui_metacall_call(void *obj, int callType, int absIndex, void **argv,
                              int *callResult = nullptr)
{
    if (!g_metacall) {
        g_metacall = (MetaCallFn)resolve("Qt6Core.dll",
            "?metacall@QMetaObject@@SAHPEAVQObject@@W4Call@1@HPEAPEAX@Z");
    }
    if (!g_metacall) return false;
    CallTask task;
    task.obj = obj;
    task.methodIndex = absIndex;
    task.callType = callType;
    task.argv = argv;
    bool ok = gui_invoke(task);
    if (callResult) *callResult = task.callResult;
    return ok;
}

static bool gui_metacall(void *obj, int absIndex, void **argv, int *callResult = nullptr)
{
    return gui_metacall_call(obj, 0, absIndex, argv, callResult);
}

static std::string handle_command(const std::string &line)
{
    if (line.rfind("callpick ", 0) == 0) {
        std::istringstream is(line.substr(9));
        is.imbue(std::locale::classic());
        unsigned long long fn = 0, a = 0, b = 0;
        long long iv = 0;
        float x = 0.0f, y = 0.0f;
        if (!(is >> fn >> a >> iv >> b >> x >> y) ||
            !fn || !readable_memory((void *)(uintptr_t)fn, 1)) {
            return "{\"ok\":false,\"error\":\"usage: callpick <fn> <rcx> <edx> <r8> <x> <y>\"}";
        }
        CallTask task;
        task.rawMode = 1;
        task.rawFn = (void *)(uintptr_t)fn;
        task.rawA = (void *)(uintptr_t)a;
        task.rawI = iv;
        task.rawB = (void *)(uintptr_t)b;
        task.rawX = x;
        task.rawY = y;
        bool ok = gui_invoke(task);
        return "{\"ok\":" + std::string(ok ? "true" : "false") +
               ",\"result\":" + (task.result ? "true" : "false") + "}";
    }
    if (line.rfind("callthis ", 0) == 0) {
        std::istringstream is(line.substr(9));
        is.imbue(std::locale::classic());
        unsigned long long fn = 0, a = 0;
        if (!(is >> fn >> a) || !fn || !readable_memory((void *)(uintptr_t)fn, 1)) {
            return "{\"ok\":false,\"error\":\"usage: callthis <fn> <this>\"}";
        }
        CallTask task;
        task.rawMode = 2;
        task.rawFn = (void *)(uintptr_t)fn;
        task.rawA = (void *)(uintptr_t)a;
        bool ok = gui_invoke(task);
        return "{\"ok\":" + std::string(ok ? "true" : "false") +
               ",\"result\":" + (task.result ? "true" : "false") + "}";
    }
    if (line.rfind("callptr ", 0) == 0) {
        unsigned long long fn = 0, a = 0;
        try {
            std::string rest = line.substr(8);
            size_t pos = 0;
            fn = std::stoull(rest, &pos, 0);
            a = std::stoull(rest.substr(pos), nullptr, 0);
        } catch (...) {
            fn = 0;
        }
        if (!fn || !readable_memory((void *)(uintptr_t)fn, 1)) {
            return "{\"ok\":false,\"error\":\"usage: callptr <fn> <this>\"}";
        }
        CallTask task;
        task.rawMode = 3;
        task.rawFn = (void *)(uintptr_t)fn;
        task.rawA = (void *)(uintptr_t)a;
        bool ok = gui_invoke(task);
        return "{\"ok\":" + std::string(ok ? "true" : "false") +
               ",\"ptr\":" + jstr(hexval((unsigned long long)task.result)) + "}";
    }
    if (line.rfind("callptr2 ", 0) == 0) {
        unsigned long long fn = 0, a = 0, b = 0;
        try {
            std::string rest = line.substr(9);
            size_t pos = 0;
            fn = std::stoull(rest, &pos, 0);
            std::string rest2 = rest.substr(pos);
            a = std::stoull(rest2, &pos, 0);
            b = std::stoull(rest2.substr(pos), nullptr, 0);
        } catch (...) {
            fn = 0;
        }
        if (!fn || !readable_memory((void *)(uintptr_t)fn, 1)) {
            return "{\"ok\":false,\"error\":\"usage: callptr2 <fn> <rcx> <rdx>\"}";
        }
        CallTask task;
        task.rawMode = 4;
        task.rawFn = (void *)(uintptr_t)fn;
        task.rawA = (void *)(uintptr_t)a;
        task.rawB = (void *)(uintptr_t)b;
        bool ok = gui_invoke(task);
        return "{\"ok\":" + std::string(ok ? "true" : "false") + "}";
    }
    if (line.rfind("hookarm ", 0) == 0) {
        unsigned long long addr = 0;
        try { addr = std::stoull(line.substr(8), nullptr, 0); } catch (...) { addr = 0; }
        if (!addr || !readable_memory((void *)(uintptr_t)addr, 16))
            return "{\"ok\":false,\"error\":\"bad hook address\"}";
        if (g_bp_target)
            return "{\"ok\":false,\"error\":\"hook already armed\"}";
        g_bp_target = (void *)(uintptr_t)addr;
        g_bp_orig = *(unsigned char *)g_bp_target;
        DWORD old = 0;
        if (!VirtualProtect(g_bp_target, 1, PAGE_EXECUTE_READWRITE, &old))
            return "{\"ok\":false,\"error\":\"VirtualProtect failed\"}";
        *(unsigned char *)g_bp_target = 0xCC;
        FlushInstructionCache(GetCurrentProcess(), g_bp_target, 1);
        VirtualProtect(g_bp_target, 1, old, &old);
        g_bp_veh = AddVectoredExceptionHandler(1, bp_veh);
        return "{\"ok\":true,\"armed\":" + std::string(g_bp_veh ? "true" : "false") +
               ",\"address\":" + jstr(hexval(addr)) + "}";
    }
    if (line == "hookstatus") {
        return "{\"ok\":true,\"hit\":" + std::string(InterlockedCompareExchange(&g_bp_hit, 0, 0) ? "true" : "false") +
               ",\"rcx\":" + jstr(hexval(g_bp_rcx)) +
               ",\"rdx\":" + jstr(hexval(g_bp_rdx)) +
               ",\"r8\":" + jstr(hexval(g_bp_r8)) +
               ",\"r9\":" + jstr(hexval(g_bp_r9)) +
               ",\"rsp\":" + jstr(hexval(g_bp_rsp)) +
               ",\"xmm3\":" + jstr(hexval(g_bp_xmm3)) +
               ",\"ret\":" + jstr(hexval(g_bp_ret)) +
               ",\"stack_n\":" + std::to_string(g_bp_stack_n) +
               ",\"stack\":" + jstr(hex_blob(g_bp_stack, g_bp_stack_n)) +
               ",\"arg_n\":" + std::to_string(g_bp_arg_n) +
               ",\"arg\":" + jstr(hex_blob(g_bp_arg, g_bp_arg_n)) +
               ",\"block_n\":" + std::to_string(g_bp_block_n) +
               ",\"block\":" + jstr(hex_blob(g_bp_block, g_bp_block_n)) +
               ",\"params_n\":" + std::to_string(g_bp_params_n) +
               ",\"params\":" + jstr(hex_blob(g_bp_params, g_bp_params_n)) +
               ",\"other_n\":" + std::to_string(g_bp_other_n) +
               ",\"other\":" + jstr(hex_blob(g_bp_other, g_bp_other_n)) +
               ",\"gz_n\":" + std::to_string(g_bp_gz_n) +
               ",\"gz\":" + jstr(hex_blob(g_bp_gz, g_bp_gz_n)) +
               ",\"ctl_n\":" + std::to_string(g_bp_ctl_n) +
               ",\"ctl\":" + jstr(hex_blob(g_bp_ctl, g_bp_ctl_n)) + "}";
    }
    if (line == "ping") {
        return "{\"ok\":true,\"pid\":" + std::to_string(GetCurrentProcessId()) + ",\"probe\":1}";
    }
    if (line == "modules") return modules_json();
    if (line == "tree" || line.rfind("meta ", 0) == 0) {
        QtApi api = qt_api();
        if (!api.ok) return "{\"ok\":false,\"error\":\"Qt exports not resolved\"}";
        std::vector<Node> nodes;
        if (!build_tree(api, nodes)) return "{\"ok\":false,\"error\":\"no QCoreApplication instance\"}";
        if (line == "tree") return tree_json(api, nodes);
        int idx = -1;
        try { idx = std::stoi(line.substr(5)); } catch (...) { idx = -1; }
        if (idx < 0 || idx >= (int)nodes.size()) return "{\"ok\":false,\"error\":\"bad node index\"}";
        return meta_json(api, nodes[(size_t)idx].ptr);
    }
    if (line.rfind("meta_addr ", 0) == 0) {
        QtApi api = qt_api();
        if (!api.ok) return "{\"ok\":false,\"error\":\"Qt exports not resolved\"}";
        unsigned long long addr = 0;
        try { addr = std::stoull(line.substr(10), nullptr, 0); } catch (...) { addr = 0; }
        if (!addr || !readable_memory((void *)(uintptr_t)addr, 8))
            return "{\"ok\":false,\"error\":\"bad or unreadable address\"}";
        return meta_json(api, (void *)(uintptr_t)addr);
    }
    if (line.rfind("call0 ", 0) == 0) {
        // Read-only PoC: invoke an invokable zero-argument method and return its
        // int result. The GUI-thread call is made through a WH_CALLWNDPROC hook.
        QtApi api = qt_api();
        if (!api.ok) return "{\"ok\":false,\"error\":\"Qt exports not resolved\"}";
        size_t sp = line.find(' ', 6);
        if (sp == std::string::npos) return "{\"ok\":false,\"error\":\"usage: call0 <node> <method>\"}";
        int nodeId = -1;
        try { nodeId = std::stoi(line.substr(6, sp - 6)); } catch (...) { nodeId = -1; }
        std::string methodName = line.substr(sp + 1);
        std::vector<Node> nodes;
        if (!build_tree(api, nodes)) return "{\"ok\":false,\"error\":\"no tree\"}";
        if (nodeId < 0 || nodeId >= (int)nodes.size()) return "{\"ok\":false,\"error\":\"bad node index\"}";
        void *obj = nodes[(size_t)nodeId].ptr;
        const void *meta = virtual_meta(obj);
        const uint32_t *sd = nullptr, *data = nullptr;
        QMetaPriv p;
        int dataOff = 0;
        if (!meta || !parse_meta(meta, sd, data, p, dataOff))
            return "{\"ok\":false,\"error\":\"no valid meta layout\"}";
        int methodOffset = 0;
        const void *sm = super_meta(meta, dataOff);
        for (int guard = 0; sm && guard < 64; ++guard) {
            const uint32_t *ssd = nullptr, *sdata = nullptr;
            QMetaPriv spv;
            int soff = 0;
            if (!parse_meta(sm, ssd, sdata, spv, soff)) break;
            methodOffset += spv.methodCount;
            sm = super_meta(sm, dataOff);
        }
        int found = -1;
        uint32_t foundFlags = 0;
        for (int i = 0; i < p.methodCount; ++i) {
            const uint32_t *m = data + p.methodData + i * 6;
            uint32_t off = sd[2 * m[0]], len = sd[2 * m[0] + 1];
            if (len > (1u << 20)) len = (1u << 20);
            std::string nm((const char *)sd + off, len);
            if (nm != methodName || m[1] != 0) continue;
            found = i;
            foundFlags = m[4];
            break;
        }
        if (found < 0) return "{\"ok\":false,\"error\":\"no zero-argument method with that name on this class\"}";
        if ((foundFlags & 0x0c) == 0x04) return "{\"ok\":false,\"error\":\"refusing to invoke a signal\"}";
        bool returnsVoid = false;
        std::string retType;
        {
            const uint32_t *fm = data + p.methodData + found * 6;
            uint32_t rti = data[fm[2]];
            if (rti & 0x80000000u) {
                uint32_t idx = rti & 0x7fffffffu;
                uint32_t off = sd[2 * idx], len = sd[2 * idx + 1];
                if (len < (1u << 20)) retType.assign((const char *)sd + off, len);
                returnsVoid = (retType == "void");
            } else {
                typedef const char *(*TypeNameFn)(int);
                TypeNameFn tn = (TypeNameFn)resolve("Qt6Core.dll", "?typeName@QMetaType@@SAPEBDH@Z");
                const char *rn = tn ? tn((int)rti) : nullptr;
                if (rn) retType = rn;
                returnsVoid = (retType == "void");
            }
        }
        if (retType != "void" && retType != "int" && retType != "bool" &&
            (retType.empty() || retType.back() != '*'))
            return "{\"ok\":false,\"error\":\"call0 supports only void/int/bool or pointer return types\"}";
        if (!g_metacall) {
            g_metacall = (MetaCallFn)resolve("Qt6Core.dll",
                "?metacall@QMetaObject@@SAHPEAVQObject@@W4Call@1@HPEAPEAX@Z");
        }
        if (!g_metacall) return "{\"ok\":false,\"error\":\"QMetaObject::metacall not resolved\"}";
        CallTask task;
        task.obj = obj;
        task.methodIndex = methodOffset + found;
        void *argv[2] = {returnsVoid ? nullptr : &task.result, nullptr};
        task.argv = argv;
        bool invoked = gui_invoke(task);
        std::string out = "{\"ok\":" + std::string(invoked ? "true" : "false") +
                          ",\"node\":" + std::to_string(nodeId) +
                          ",\"class\":" + jstr(nodes[(size_t)nodeId].cls) +
                          ",\"method\":" + jstr(methodName) +
                          ",\"absoluteIndex\":" + std::to_string(task.methodIndex) +
                          ",\"callResult\":" + std::to_string(task.callResult) +
                          ",\"int_result\":" + std::to_string(task.result) +
                          ",\"returnType\":" + jstr(retType) +
                          ",\"ptr_result\":" + jstr(hexval((unsigned long long)task.result)) + "}";
        if (!invoked) out = "{\"ok\":false,\"error\":\"GUI invoke failed or timed out\"}";
        return out;
    }
    if (line.rfind("call ", 0) == 0) {
        // Invoke a method with simple scalar arguments on the GUI thread.
        // Supported argument types: int/uint/short/ushort/long/ulong/long long/
        // ulong long, bool, float, double. Complex Qt/osg types are refused for now.
        QtApi api = qt_api();
        if (!api.ok) return "{\"ok\":false,\"error\":\"Qt exports not resolved\"}";
        std::vector<std::string> tok;
        size_t start = 0;
        while (start < line.size()) {
            while (start < line.size() && line[start] == ' ') ++start;
            if (start >= line.size()) break;
            if (line[start] == '"') {
                size_t end = line.find('"', start + 1);
                if (end == std::string::npos) end = line.size();
                tok.push_back(line.substr(start + 1, end - start - 1));
                start = end + 1;
            } else {
                size_t end = line.find(' ', start);
                if (end == std::string::npos) end = line.size();
                tok.push_back(line.substr(start, end - start));
                start = end + 1;
            }
        }
        if (tok.size() < 3) return "{\"ok\":false,\"error\":\"usage: call <node> <method> [args...]\"}";
        int nodeId = -1;
        void *obj = nullptr;
        std::string classHint;
        if (tok[1].rfind("0x", 0) == 0 || tok[1].rfind("0X", 0) == 0) {
            unsigned long long addr = 0;
            try { addr = std::stoull(tok[1], nullptr, 0); } catch (...) { addr = 0; }
            if (!addr || !readable_memory((void *)(uintptr_t)addr, 8))
                return "{\"ok\":false,\"error\":\"bad object address\"}";
            obj = (void *)(uintptr_t)addr;
            classHint = class_of(api, obj);
        } else {
            try { nodeId = std::stoi(tok[1]); } catch (...) { nodeId = -1; }
        }
        std::string methodName = tok[2];
        int argCount = (int)tok.size() - 3;
        std::vector<Node> nodes;
        if (!obj) {
            if (!build_tree(api, nodes)) return "{\"ok\":false,\"error\":\"no tree\"}";
            if (nodeId < 0 || nodeId >= (int)nodes.size()) return "{\"ok\":false,\"error\":\"bad node index\"}";
            obj = nodes[(size_t)nodeId].ptr;
            classHint = nodes[(size_t)nodeId].cls;
        }
        const void *meta = virtual_meta(obj);
        const uint32_t *sd = nullptr, *data = nullptr;
        QMetaPriv p;
        int dataOff = 0;
        if (!meta || !parse_meta(meta, sd, data, p, dataOff))
            return "{\"ok\":false,\"error\":\"no valid meta layout\"}";
        int methodOffset = 0;
        const void *sm = super_meta(meta, dataOff);
        for (int guard = 0; sm && guard < 64; ++guard) {
            const uint32_t *ssd = nullptr, *sdata = nullptr;
            QMetaPriv spv;
            int soff = 0;
            if (!parse_meta(sm, ssd, sdata, spv, soff)) break;
            methodOffset += spv.methodCount;
            sm = super_meta(sm, dataOff);
        }
        typedef const char *(*TypeNameFn)(int);
        TypeNameFn tn = (TypeNameFn)resolve("Qt6Core.dll", "?typeName@QMetaType@@SAPEBDH@Z");
        auto type_name = [&](uint32_t ti) -> std::string {
            if (ti & 0x80000000u) {
                uint32_t idx = ti & 0x7fffffffu;
                uint32_t off = sd[2 * idx], len = sd[2 * idx + 1];
                if (len > (1u << 20)) return "";
                return std::string((const char *)sd + off, len);
            }
            const char *s = tn ? tn((int)ti) : nullptr;
            return s ? std::string(s) : ("#" + std::to_string(ti));
        };
        int found = -1;
        uint32_t foundFlags = 0;
        std::vector<std::string> argTypes;
        for (int i = 0; i < p.methodCount; ++i) {
            const uint32_t *m = data + p.methodData + i * 6;
            uint32_t off = sd[2 * m[0]], len = sd[2 * m[0] + 1];
            if (len > (1u << 20)) continue;
            if (std::string((const char *)sd + off, len) != methodName) continue;
            if ((int)m[1] != argCount) continue;
            std::vector<std::string> ats;
            bool supported = true;
            for (int k = 0; k < argCount; ++k) {
                std::string ty = type_name(data[m[2] + 1 + k]);
                if (ty != "int" && ty != "uint" && ty != "short" && ty != "ushort" &&
                    ty != "long" && ty != "ulong" && ty != "long long" && ty != "ulong long" &&
                    ty != "qint64" && ty != "quint64" && ty != "bool" && ty != "float" &&
                    ty != "double" && ty != "QString" && ty != "QVariant" &&
                    (ty.empty() || ty.back() != '*')) {
                    supported = false;
                    break;
                }
                ats.push_back(ty);
            }
            if (!supported) continue;
            found = i;
            foundFlags = m[4];
            argTypes = ats;
            break;
        }
        if (found < 0)
            return "{\"ok\":false,\"error\":\"no invokable method with this name/arity and scalar arg types\"}";
        if ((foundFlags & 0x0c) == 0x04) return "{\"ok\":false,\"error\":\"refusing to invoke a signal\"}";
        const uint32_t *fm = data + p.methodData + found * 6;
        std::string retType = type_name(data[fm[2]]);
        unsigned char storage[512] = {};
        alignas(16) unsigned char complexResult[256] = {};
        size_t used = 0;
        void *argv[18] = {};
        CallTask task;
        task.obj = obj;
        task.methodIndex = methodOffset + found;
        task.argv = argv;
        bool simpleResult = (retType == "void" || retType == "int" || retType == "bool" ||
                             (!retType.empty() && retType.back() == '*'));
        argv[0] = (retType == "void") ? nullptr : (simpleResult ? (void *)&task.result : (void *)complexResult);
        for (int k = 0; k < argCount; ++k) {
            const std::string &ty = argTypes[k];
            const std::string &value = tok[(size_t)k + 3];
            size_t align = (ty == "double" || ty == "qint64" || ty == "quint64" ||
                            ty == "long long" || ty == "ulong long" || ty == "QString") ? 8 : 4;
            used = (used + align - 1) & ~(align - 1);
            if (used + 32 > sizeof(storage))
                return "{\"ok\":false,\"error\":\"too many/large arguments\"}";
            unsigned char *slot = storage + used;
            try {
                if (ty == "bool") {
                    bool v = value == "1" || value == "true" || value == "True";
                    std::memcpy(slot, &v, sizeof(v));
                    used += 1;
                } else if (ty == "float") {
                    float v = 0;
                    parse_float_locale(value, v);
                    std::memcpy(slot, &v, sizeof(v));
                    used += 4;
                } else if (ty == "double") {
                    double v = 0;
                    parse_double_locale(value, v);
                    std::memcpy(slot, &v, sizeof(v));
                    used += 8;
                } else if (ty == "QString") {
                    QStringLite q = make_qstring_utf8(value);
                    std::memcpy(slot, &q, sizeof(q));
                    used += sizeof(q);
                } else if (ty == "QVariant") {
                    if (value.rfind("s:", 0) == 0) {
                        QStringLite q = make_qstring_utf8(value.substr(2));
                        typedef void (*CtorQStringFn)(void *, const void *);
                        CtorQStringFn ctor = (CtorQStringFn)resolve(
                            "Qt6Core.dll", "??0QVariant@@QEAA@AEBVQString@@@Z");
                        if (!ctor) return "{\"ok\":false,\"error\":\"QVariant(QString) ctor missing\"}";
                        ctor(slot, &q);
                    } else if (value.rfind("i:", 0) == 0) {
                        int iv = 0;
                        try { iv = std::stoi(value.substr(2)); } catch (...) { iv = 0; }
                        typedef void (*CtorIntFn)(void *, int);
                        CtorIntFn ctor = (CtorIntFn)resolve("Qt6Core.dll", "??0QVariant@@QEAA@H@Z");
                        if (!ctor) return "{\"ok\":false,\"error\":\"QVariant(int) ctor missing\"}";
                        ctor(slot, iv);
                    } else {
                        return "{\"ok\":false,\"error\":\"QVariant arg must be s:<text> or i:<int>\"}";
                    }
                    used += 32;
                } else if (!ty.empty() && ty.back() == '*') {
                    unsigned long long v = 0;
                    v = std::stoull(value, nullptr, 0);
                    std::memcpy(slot, &v, sizeof(v));
                    used += 8;
                } else if (ty == "int" || ty == "uint" || ty == "short" || ty == "ushort" || ty == "long") {
                    int v = std::stoi(value);
                    std::memcpy(slot, &v, sizeof(v));
                    used += 4;
                } else {
                    long long v = std::stoll(value);
                    std::memcpy(slot, &v, sizeof(v));
                    used += 8;
                }
            } catch (...) {
                return "{\"ok\":false,\"error\":\"bad numeric argument\"}";
            }
            argv[k + 1] = slot;
        }
        if (!g_metacall) {
            g_metacall = (MetaCallFn)resolve("Qt6Core.dll",
                "?metacall@QMetaObject@@SAHPEAVQObject@@W4Call@1@HPEAPEAX@Z");
        }
        if (!g_metacall) return "{\"ok\":false,\"error\":\"QMetaObject::metacall not resolved\"}";
        bool invoked = gui_invoke(task);
        if (!invoked) return "{\"ok\":false,\"error\":\"GUI invoke failed or timed out\"}";
        std::string extra;
        if (retType == "QString") {
            QStringLite q;
            std::memcpy(&q, complexResult, sizeof(q));
            extra = ",\"value\":" + jstr(utf16_to_utf8(q.ptr, q.size));
        } else if (retType == "QVariant" || retType == "QVariantList" || retType == "QVariantMap") {
            const void *qvp = complexResult;
            unsigned char qvStorage[128] = {};
            if (retType == "QVariantList") {
                if (qvariant_from_list(qvStorage, complexResult)) qvp = qvStorage;
                else qvp = nullptr;
            } else if (retType == "QVariantMap") {
                if (qvariant_from_map(qvStorage, complexResult)) qvp = qvStorage;
                else qvp = nullptr;
            }
            std::string jsonText;
            if (qvp) {
                g_jsonDebug.clear();
                if (qvariant_to_json(qvp, jsonText)) extra = ",\"json\":" + jstr(jsonText);
                else extra = ",\"json_debug\":" + jstr(g_jsonDebug);
            }
        } else if (retType == "QVector2D") {
            float v[2] = {0, 0};
            std::memcpy(v, complexResult, sizeof(v));
            extra = ",\"value\":{\"x\":" + jstr(std::to_string(v[0])) +
                    ",\"y\":" + jstr(std::to_string(v[1])) + "}";
        } else if (retType == "QPoint") {
            int v[2] = {0, 0};
            std::memcpy(v, complexResult, sizeof(v));
            extra = ",\"value\":{\"x\":" + std::to_string(v[0]) +
                    ",\"y\":" + std::to_string(v[1]) + "}";
        }
        std::string out = "{\"ok\":true,\"node\":" + std::to_string(nodeId) +
                          ",\"class\":" + jstr(classHint) +
                          ",\"method\":" + jstr(methodName) +
                          ",\"absoluteIndex\":" + std::to_string(task.methodIndex) +
                          ",\"argc\":" + std::to_string(argCount) +
                          ",\"returnType\":" + jstr(retType) +
                          ",\"callResult\":" + std::to_string(task.callResult) +
                          ",\"int_result\":" + std::to_string(task.result) +
                          ",\"ptr_result\":" + jstr(hexval((unsigned long long)task.result)) +
                          extra + "}";
        return out;
    }
    if (line == "models") {
        QtApi api = qt_api();
        if (!api.ok) return "{\"ok\":false,\"error\":\"Qt exports not resolved\"}";
        std::vector<Node> nodes;
        if (!build_tree(api, nodes)) return "{\"ok\":false,\"error\":\"no tree\"}";
        void *app = nullptr;
        for (const auto &n : nodes) if (n.cls == "AppGlobal") { app = n.ptr; break; }
        if (!app) return "{\"ok\":false,\"error\":\"AppGlobal not found\"}";
        int mi = 0; uint32_t fl = 0;
        if (!find_method_abs(app, "getmodelListDataModel", 0, mi, fl))
            return "{\"ok\":false,\"error\":\"getmodelListDataModel not found\"}";
        void *ml = nullptr;
        void *a1[2] = {&ml, nullptr};
        if (!gui_metacall(app, mi, a1) || !ml || !readable_memory(ml, 8))
            return "{\"ok\":false,\"error\":\"getmodelListDataModel failed\"}";
        int idxIds = 0, idxModels = 0; uint32_t f2 = 0;
        if (!find_method_abs(ml, "getAllModelsIds", 0, idxIds, f2) ||
            !find_method_abs(ml, "getAllModels", 0, idxModels, f2))
            return "{\"ok\":false,\"error\":\"model list methods not found\"}";
        QListLite ids = {}, models = {};
        void *a2[2] = {&ids, nullptr};
        if (!gui_metacall(ml, idxIds, a2)) return "{\"ok\":false,\"error\":\"getAllModelsIds failed\"}";
        a2[0] = &models;
        if (!gui_metacall(ml, idxModels, a2)) return "{\"ok\":false,\"error\":\"getAllModels failed\"}";
        long long n = models.size;
        if (n < 0 || n > 10000 || (n > 0 && (!models.ptr || !readable_memory(models.ptr, (size_t)n * 8))))
            return "{\"ok\":false,\"error\":\"invalid model list returned\"}";
        int idxName = 0; uint32_t f3 = 0;
        bool hasName = find_method_abs(ml, "getModelNameForId", 1, idxName, f3);
        int selectedRow = -1;
        int idxSelected = 0;
        if (find_method_abs(ml, "selectedRow", 0, idxSelected, f3)) {
            void *sa[2] = {&selectedRow, nullptr};
            if (!gui_metacall(ml, idxSelected, sa)) selectedRow = -1;
        }
        std::string out = "{\"ok\":true,\"count\":" + std::to_string(n) +
                          ",\"selectedRow\":" + std::to_string(selectedRow) + ",\"models\":[";
        for (long long i = 0; i < n; ++i) {
            int id = -1;
            if (ids.ptr && i < ids.size && readable_memory((char *)ids.ptr + i * 4, 4))
                id = *(int *)((char *)ids.ptr + i * 4);
            void *mp = ((void **)models.ptr)[i];
            std::string cls = mp ? class_of(api, mp) : "";
            std::string name;
            if (hasName && ids.ptr && i < ids.size) {
                QStringLite qs;
                void *na[2] = {&qs, &id};
                if (gui_metacall(ml, idxName, na) && qs.ptr && qs.size >= 0)
                    name = utf16_to_utf8(qs.ptr, qs.size);
            }
            if (i) out += ",";
            out += "{\"id\":" + std::to_string(id) + ",\"address\":" + jstr(hexval((unsigned long long)mp)) +
                   ",\"class\":" + jstr(cls) + ",\"name\":" + jstr(name) + "}";
        }
        out += "]}";
        return out;
    }
    if (line.rfind("selectmodel ", 0) == 0) {
        QtApi api = qt_api();
        if (!api.ok) return "{\"ok\":false,\"error\":\"Qt exports not resolved\"}";
        std::vector<Node> nodes;
        if (!build_tree(api, nodes)) return "{\"ok\":false,\"error\":\"no tree\"}";
        void *app = nullptr;
        for (const auto &n : nodes) if (n.cls == "AppGlobal") { app = n.ptr; break; }
        if (!app) return "{\"ok\":false,\"error\":\"AppGlobal not found\"}";
        int mi = 0; uint32_t fl = 0;
        if (!find_method_abs(app, "getmodelListDataModel", 0, mi, fl))
            return "{\"ok\":false,\"error\":\"getmodelListDataModel not found\"}";
        void *ml = nullptr;
        void *a1[2] = {&ml, nullptr};
        if (!gui_metacall(app, mi, a1) || !ml)
            return "{\"ok\":false,\"error\":\"getmodelListDataModel failed\"}";
        int id = -1;
        try { id = std::stoi(line.substr(12)); } catch (...) { id = -1; }
        int idx = 0; uint32_t f2 = 0;
        if (!find_method_abs(ml, "onSelectModelOnly", 1, idx, f2) &&
            !find_method_abs(ml, "selectOne", 1, idx, f2))
            return "{\"ok\":false,\"error\":\"select method not found\"}";
        void *argv[2] = {nullptr, &id};
        int cr = 0;
        bool ok = gui_metacall(ml, idx, argv, &cr);
        return "{\"ok\":" + std::string(ok ? "true" : "false") +
               ",\"id\":" + std::to_string(id) + ",\"callResult\":" + std::to_string(cr) + "}";
    }
    if (line == "selectall") {
        QtApi api = qt_api();
        if (!api.ok) return "{\"ok\":false,\"error\":\"Qt exports not resolved\"}";
        std::vector<Node> nodes;
        if (!build_tree(api, nodes)) return "{\"ok\":false,\"error\":\"no tree\"}";
        void *app = nullptr;
        for (const auto &n : nodes) if (n.cls == "AppGlobal") { app = n.ptr; break; }
        if (!app) return "{\"ok\":false,\"error\":\"AppGlobal not found\"}";
        int mi = 0; uint32_t fl = 0;
        if (!find_method_abs(app, "getmodelListDataModel", 0, mi, fl))
            return "{\"ok\":false,\"error\":\"getmodelListDataModel not found\"}";
        void *ml = nullptr;
        void *a1[2] = {&ml, nullptr};
        if (!gui_metacall(app, mi, a1) || !ml)
            return "{\"ok\":false,\"error\":\"getmodelListDataModel failed\"}";
        int idx = 0; uint32_t f2 = 0;
        if (!find_method_abs(ml, "onSelectModelAll", 1, idx, f2))
            return "{\"ok\":false,\"error\":\"onSelectModelAll not found\"}";
        bool yes = true;
        void *argv[2] = {nullptr, &yes};
        int cr = 0;
        bool ok = gui_metacall(ml, idx, argv, &cr);
        return "{\"ok\":" + std::string(ok ? "true" : "false") +
               ",\"callResult\":" + std::to_string(cr) + "}";
    }
    if (line == "clearscene") {
        QtApi api = qt_api();
        if (!api.ok) return "{\"ok\":false,\"error\":\"Qt exports not resolved\"}";
        std::vector<Node> nodes;
        if (!build_tree(api, nodes)) return "{\"ok\":false,\"error\":\"no tree\"}";
        void *app = nullptr, *cm = nullptr;
        for (const auto &n : nodes) {
            if (n.cls == "AppGlobal" && !app) app = n.ptr;
            if (n.cls == "command_manager") cm = n.ptr;
        }
        if (!app || !cm) return "{\"ok\":false,\"error\":\"AppGlobal/command_manager not found\"}";
        int mi = 0; uint32_t fl = 0;
        if (!find_method_abs(app, "getmodelListDataModel", 0, mi, fl))
            return "{\"ok\":false,\"error\":\"getmodelListDataModel not found\"}";
        void *ml = nullptr;
        void *a1[2] = {&ml, nullptr};
        if (!gui_metacall(app, mi, a1) || !ml)
            return "{\"ok\":false,\"error\":\"getmodelListDataModel failed\"}";
        int idxAll = 0; uint32_t f2 = 0;
        if (!find_method_abs(ml, "onSelectModelAll", 1, idxAll, f2))
            return "{\"ok\":false,\"error\":\"onSelectModelAll not found\"}";
        bool yes = true;
        void *selectArgs[2] = {nullptr, &yes};
        int cr1 = 0;
        if (!gui_metacall(ml, idxAll, selectArgs, &cr1))
            return "{\"ok\":false,\"error\":\"select all failed\"}";
        int idxDel = 0;
        if (!find_method_abs(cm, "command_delete_selected_model", 0, idxDel, f2))
            return "{\"ok\":false,\"error\":\"command_delete_selected_model not found\"}";
        void *delArgs[1] = {nullptr};
        int cr2 = 0;
        bool ok = gui_metacall(cm, idxDel, delArgs, &cr2);
        return "{\"ok\":" + std::string(ok ? "true" : "false") +
               ",\"selectCallResult\":" + std::to_string(cr1) +
               ",\"deleteCallResult\":" + std::to_string(cr2) + "}";
    }
    if (line.rfind("fixmodels ", 0) == 0) {
        QtApi api = qt_api();
        if (!api.ok) return "{\"ok\":false,\"error\":\"Qt exports not resolved\"}";
        std::vector<Node> nodes;
        if (!build_tree(api, nodes)) return "{\"ok\":false,\"error\":\"no tree\"}";
        void *app = nullptr;
        for (const auto &n : nodes) if (n.cls == "AppGlobal") { app = n.ptr; break; }
        if (!app) return "{\"ok\":false,\"error\":\"AppGlobal not found\"}";
        std::vector<int> ids;
        std::string rest = line.substr(10);
        size_t p = 0;
        while (p < rest.size()) {
            size_t e = rest.find_first_of(", ", p);
            if (e == std::string::npos) e = rest.size();
            if (e > p) {
                try { ids.push_back(std::stoi(rest.substr(p, e - p))); } catch (...) {}
            }
            p = e + 1;
        }
        int idx = 0; uint32_t fl = 0;
        if (!find_method_abs(app, "fixModelByIds", 1, idx, fl))
            return "{\"ok\":false,\"error\":\"fixModelByIds not found\"}";
        QListLite list = make_qlist_int(ids);
        void *argv[2] = {nullptr, &list};
        int cr = 0;
        bool ok = gui_metacall(app, idx, argv, &cr);
        return "{\"ok\":" + std::string(ok ? "true" : "false") +
               ",\"ids\":" + jstr([&]() {
                   std::string s;
                   for (size_t i = 0; i < ids.size(); ++i) { if (i) s += ","; s += std::to_string(ids[i]); }
                   return s;
               }()) + ",\"callResult\":" + std::to_string(cr) + "}";
    }
    if (line.rfind("loadmodel ", 0) == 0) {
        std::string path = line.substr(10);
        bool flag = false;
        size_t sp = path.rfind(' ');
        if (sp != std::string::npos) {
            std::string last = path.substr(sp + 1);
            if (last == "true" || last == "false" || last == "1" || last == "0") {
                flag = (last == "true" || last == "1");
                path = path.substr(0, sp);
            }
        }
        QtApi api = qt_api();
        if (!api.ok) return "{\"ok\":false,\"error\":\"Qt exports not resolved\"}";
        std::vector<Node> nodes;
        if (!build_tree(api, nodes)) return "{\"ok\":false,\"error\":\"no tree\"}";
        void *app = nullptr;
        for (const auto &n : nodes) if (n.cls == "AppGlobal") { app = n.ptr; break; }
        if (!app) return "{\"ok\":false,\"error\":\"AppGlobal not found\"}";
        int idx = 0; uint32_t fl = 0;
        if (!find_method_abs(app, "loadModel", 2, idx, fl))
            return "{\"ok\":false,\"error\":\"loadModel(QStringList,bool) not found\"}";
        QStringListLite list = make_qstringlist_one(path);
        if (!list.d || !list.ptr)
            return "{\"ok\":false,\"error\":\"could not construct QStringList\"}";
        void *argv[3] = {nullptr, &list, &flag};
        int callResult = 0;
        bool ok = gui_metacall(app, idx, argv, &callResult);
        return "{\"ok\":" + std::string(ok ? "true" : "false") +
               ",\"path\":" + jstr(path) + ",\"flag\":" + std::string(flag ? "true" : "false") +
               ",\"absoluteIndex\":" + std::to_string(idx) +
               ",\"callResult\":" + std::to_string(callResult) + "}";
    }
    if (line.rfind("qstring ", 0) == 0) {
        QStringLite q = make_qstring_utf8(line.substr(8));
        return "{\"ok\":true,\"d\":" + jstr(hexval((unsigned long long)q.d)) +
               ",\"ptr\":" + jstr(hexval((unsigned long long)q.ptr)) +
               ",\"size\":" + std::to_string(q.size) +
               ",\"text\":" + jstr(utf16_to_utf8(q.ptr, q.size)) + "}";
    }
    if (line.rfind("qlist ", 0) == 0) {
        QStringListLite l = make_qstringlist_one(line.substr(6));
        QStringLite q = {};
        if (l.ptr) std::memcpy(&q, l.ptr, sizeof(q));
        return "{\"ok\":true,\"d\":" + jstr(hexval((unsigned long long)l.d)) +
               ",\"ptr\":" + jstr(hexval((unsigned long long)l.ptr)) +
               ",\"size\":" + std::to_string(l.size) +
               ",\"qsize\":" + std::to_string(q.size) +
               ",\"text\":" + jstr(utf16_to_utf8(q.ptr, q.size)) + "}";
    }
    if (line.rfind("importvar ", 0) == 0) {
        std::string path = line.substr(10);
        QtApi api = qt_api();
        if (!api.ok) return "{\"ok\":false,\"error\":\"Qt exports not resolved\"}";
        std::vector<Node> nodes;
        if (!build_tree(api, nodes)) return "{\"ok\":false,\"error\":\"no tree\"}";
        void *dlg = nullptr;
        for (const auto &n : nodes) {
            if (n.cls.rfind("ImportFilesDialog_QMLTYPE_", 0) == 0) { dlg = n.ptr; break; }
        }
        if (!dlg) return "{\"ok\":false,\"error\":\"ImportFilesDialog object not found\"}";
        int idx = 0; uint32_t fl = 0;
        if (!find_method_abs(dlg, "importModelFiles", 1, idx, fl))
            return "{\"ok\":false,\"error\":\"importModelFiles(QVariant) not found\"}";
        QStringListLite list = make_qstringlist_one(path);
        unsigned char qvar[128] = {};
        if (!make_qvariant_qstringlist(qvar, list))
            return "{\"ok\":false,\"error\":\"QVariant ctor not resolved\"}";
        unsigned char resultBuf[128] = {};
        void *argv[2] = {resultBuf, qvar};
        int cr = 0;
        bool ok = gui_metacall(dlg, idx, argv, &cr);
        return "{\"ok\":" + std::string(ok ? "true" : "false") +
               ",\"path\":" + jstr(path) + ",\"absoluteIndex\":" + std::to_string(idx) +
               ",\"callResult\":" + std::to_string(cr) + "}";
    }
    if (line.rfind("prop_addr ", 0) == 0) {
        QtApi api = qt_api();
        if (!api.ok) return "{\"ok\":false,\"error\":\"Qt exports not resolved\"}";
        std::string rest = line.substr(10);
        size_t sp = rest.find(' ');
        if (sp == std::string::npos) return "{\"ok\":false,\"error\":\"usage: prop_addr <hex> <name>\"}";
        unsigned long long addr = 0;
        try { addr = std::stoull(rest.substr(0, sp), nullptr, 0); } catch (...) { addr = 0; }
        std::string propName = rest.substr(sp + 1);
        if (!addr || !readable_memory((void *)(uintptr_t)addr, 8))
            return "{\"ok\":false,\"error\":\"bad address\"}";
        void *obj = (void *)(uintptr_t)addr;
        const void *meta = virtual_meta(obj);
        const uint32_t *sd = nullptr, *data = nullptr;
        QMetaPriv p;
        int dataOff = 0;
        if (!meta || !parse_meta(meta, sd, data, p, dataOff))
            return "{\"ok\":false,\"error\":\"no valid meta layout\"}";
        int offset = 0;
        const void *sm = super_meta(meta, dataOff);
        for (int guard = 0; sm && guard < 64; ++guard) {
            const uint32_t *ssd = nullptr, *sdata = nullptr;
            QMetaPriv spv;
            int soff = 0;
            if (!parse_meta(sm, ssd, sdata, spv, soff)) break;
            offset += spv.propertyCount;
            sm = super_meta(sm, dataOff);
        }
        int found = -1;
        uint32_t typeInfo = 0;
        for (int i = 0; i < p.propertyCount; ++i) {
            const uint32_t *pr = data + p.propertyData + i * 5;
            uint32_t off = sd[2 * pr[0]], len = sd[2 * pr[0] + 1];
            if (len > (1u << 20)) continue;
            if (std::string((const char *)sd + off, len) == propName) {
                found = i;
                typeInfo = pr[1];
                break;
            }
        }
        if (found < 0) return "{\"ok\":false,\"error\":\"property not found\"}";
        typedef const char *(*TypeNameFn)(int);
        TypeNameFn tn = (TypeNameFn)resolve("Qt6Core.dll", "?typeName@QMetaType@@SAPEBDH@Z");
        std::string ty;
        if (typeInfo & 0x80000000u) {
            uint32_t idx = typeInfo & 0x7fffffffu;
            uint32_t off = sd[2 * idx], len = sd[2 * idx + 1];
            if (len < (1u << 20)) ty.assign((const char *)sd + off, len);
        } else if (tn) {
            const char *s = tn((int)typeInfo);
            if (s) ty = s;
        }
        unsigned char buf[256] = {};
        void *argv[1] = {buf};
        int cr = 0;
        bool ok = gui_metacall_call(obj, 1 /* ReadProperty */, offset + found, argv, &cr);
        if (!ok) return "{\"ok\":false,\"error\":\"GUI property read failed\"}";
        std::string out = "{\"ok\":true,\"name\":" + jstr(propName) + ",\"type\":" + jstr(ty) +
                          ",\"callResult\":" + std::to_string(cr);
        if (ty == "bool") {
            out += ",\"value\":" + std::string(*(bool *)buf ? "true" : "false");
        } else if (ty == "int" || ty == "uint" || ty == "short" || ty == "ushort" ||
                   ty == "long" || ty == "uint32_t" || ty == "quint32") {
            int v = 0; std::memcpy(&v, buf, 4);
            out += ",\"value\":" + std::to_string(v);
        } else if (ty == "double") {
            double v = 0; std::memcpy(&v, buf, 8);
            out += ",\"value\":" + jstr(std::to_string(v));
        } else if (ty == "float") {
            float v = 0; std::memcpy(&v, buf, 4);
            out += ",\"value\":" + jstr(std::to_string(v));
        } else if (ty == "QVector3D") {
            float v[3] = {0, 0, 0}; std::memcpy(v, buf, sizeof(v));
            out += ",\"value\":{\"x\":" + jstr(std::to_string(v[0])) +
                   ",\"y\":" + jstr(std::to_string(v[1])) +
                   ",\"z\":" + jstr(std::to_string(v[2])) + "}";
        } else if (ty == "QString") {
            QStringLite q; std::memcpy(&q, buf, sizeof(q));
            out += ",\"value\":" + jstr(utf16_to_utf8(q.ptr, q.size));
        } else if (ty == "QVariant" || ty == "QVariantList" || ty == "QVariantMap") {
            std::string jsonText;
            g_jsonDebug.clear();
            if (qvariant_to_json(buf, jsonText))
                out += ",\"json\":" + jstr(jsonText);
            else
                out += ",\"value_hex\":" + jstr(hexval(*(unsigned long long *)buf)) +
                       ",\"json_debug\":" + jstr(g_jsonDebug);
        } else if (!ty.empty() && ty.back() == '*') {
            void *vp = nullptr; std::memcpy(&vp, buf, 8);
            out += ",\"value\":" + jstr(hexval((unsigned long long)vp));
        } else {
            out += ",\"value_hex\":" + jstr(hexval(*(unsigned long long *)buf));
        }
        out += "}";
        return out;
    }
    if (line.rfind("setprop_addr ", 0) == 0) {
        QtApi api = qt_api();
        if (!api.ok) return "{\"ok\":false,\"error\":\"Qt exports not resolved\"}";
        std::string rest = line.substr(13);
        size_t sp1 = rest.find(' ');
        size_t sp2 = (sp1 == std::string::npos) ? std::string::npos : rest.find(' ', sp1 + 1);
        if (sp1 == std::string::npos || sp2 == std::string::npos)
            return "{\"ok\":false,\"error\":\"usage: setprop_addr <hex> <name> <value>\"}";
        unsigned long long addr = 0;
        try { addr = std::stoull(rest.substr(0, sp1), nullptr, 0); } catch (...) { addr = 0; }
        std::string propName = rest.substr(sp1 + 1, sp2 - sp1 - 1);
        std::string valueText = rest.substr(sp2 + 1);
        if (!addr || !readable_memory((void *)(uintptr_t)addr, 8))
            return "{\"ok\":false,\"error\":\"bad address\"}";
        void *obj = (void *)(uintptr_t)addr;
        const void *meta = virtual_meta(obj);
        const uint32_t *sd = nullptr, *data = nullptr;
        QMetaPriv p;
        int dataOff = 0;
        if (!meta || !parse_meta(meta, sd, data, p, dataOff))
            return "{\"ok\":false,\"error\":\"no valid meta layout\"}";
        int offset = 0;
        const void *sm = super_meta(meta, dataOff);
        for (int guard = 0; sm && guard < 64; ++guard) {
            const uint32_t *ssd = nullptr, *sdata = nullptr;
            QMetaPriv spv;
            int soff = 0;
            if (!parse_meta(sm, ssd, sdata, spv, soff)) break;
            offset += spv.propertyCount;
            sm = super_meta(sm, dataOff);
        }
        int found = -1;
        uint32_t typeInfo = 0;
        for (int i = 0; i < p.propertyCount; ++i) {
            const uint32_t *pr = data + p.propertyData + i * 5;
            uint32_t off = sd[2 * pr[0]], len = sd[2 * pr[0] + 1];
            if (len > (1u << 20)) continue;
            if (std::string((const char *)sd + off, len) == propName) {
                found = i; typeInfo = pr[1]; break;
            }
        }
        if (found < 0) return "{\"ok\":false,\"error\":\"property not found\"}";
        typedef const char *(*TypeNameFn)(int);
        TypeNameFn tn = (TypeNameFn)resolve("Qt6Core.dll", "?typeName@QMetaType@@SAPEBDH@Z");
        std::string ty;
        if (typeInfo & 0x80000000u) {
            uint32_t idx = typeInfo & 0x7fffffffu;
            uint32_t off = sd[2 * idx], len = sd[2 * idx + 1];
            if (len < (1u << 20)) ty.assign((const char *)sd + off, len);
        } else if (tn) {
            const char *s = tn((int)typeInfo);
            if (s) ty = s;
        }
        unsigned char buf[256] = {};
        if (ty == "bool") {
            bool v = (valueText == "true" || valueText == "True" || valueText == "1");
            std::memcpy(buf, &v, sizeof(v));
        } else if (ty == "int" || ty == "uint" || ty == "short" || ty == "ushort" ||
                   ty == "long" || ty == "uint32_t" || ty == "quint32") {
            int v = 0;
            try { v = std::stoi(valueText); } catch (...) { v = 0; }
            std::memcpy(buf, &v, sizeof(v));
        } else if (ty == "double") {
            double v = 0;
            parse_double_locale(valueText, v);
            std::memcpy(buf, &v, sizeof(v));
        } else if (ty == "float") {
            float v = 0;
            parse_float_locale(valueText, v);
            std::memcpy(buf, &v, sizeof(v));
        } else if (ty == "QString") {
            QStringLite q = make_qstring_utf8(valueText);
            std::memcpy(buf, &q, sizeof(q));
        } else {
            return "{\"ok\":false,\"error\":\"unsupported property type: " + ty + "\"}";
        }
        void *argv[1] = {buf};
        int cr = 0;
        bool ok = gui_metacall_call(obj, 2 /* WriteProperty */, offset + found, argv, &cr);
        return "{\"ok\":" + std::string(ok ? "true" : "false") +
               ",\"name\":" + jstr(propName) + ",\"type\":" + jstr(ty) +
               ",\"callResult\":" + std::to_string(cr) + "}";
    }
    if (line.rfind("callany0 ", 0) == 0) {
        QtApi api = qt_api();
        if (!api.ok) return "{\"ok\":false,\"error\":\"Qt exports not resolved\"}";
        std::vector<std::string> tok;
        size_t start = 0;
        while (start <= line.size()) {
            size_t end = line.find(' ', start);
            if (end == std::string::npos) end = line.size();
            if (end > start) tok.push_back(line.substr(start, end - start));
            start = end + 1;
            if (end == line.size()) break;
        }
        if (tok.size() != 3) return "{\"ok\":false,\"error\":\"usage: callany0 <node> <method>\"}";
        int nodeId = -1;
        try { nodeId = std::stoi(tok[1]); } catch (...) { nodeId = -1; }
        std::vector<Node> nodes;
        if (!build_tree(api, nodes)) return "{\"ok\":false,\"error\":\"no tree\"}";
        if (nodeId < 0 || nodeId >= (int)nodes.size()) return "{\"ok\":false,\"error\":\"bad node index\"}";
        void *obj = nodes[(size_t)nodeId].ptr;
        const void *meta = virtual_meta(obj);
        const uint32_t *sd0 = nullptr, *data0 = nullptr;
        QMetaPriv p0;
        int dataOff = 0;
        if (!meta || !parse_meta(meta, sd0, data0, p0, dataOff))
            return "{\"ok\":false,\"error\":\"no valid meta layout\"}";
        std::vector<const void *> chain;
        for (const void *cur = meta; cur && chain.size() < 64; cur = super_meta(cur, dataOff))
            chain.push_back(cur);
        int found = -1;
        int absIndex = 0;
        for (int i = 0; i < (int)chain.size() && found < 0; ++i) {
            const uint32_t *sd = nullptr, *data = nullptr;
            QMetaPriv p;
            int off = 0;
            if (!parse_meta(chain[(size_t)i], sd, data, p, off)) continue;
            int base = 0;
            for (int j = i + 1; j < (int)chain.size(); ++j) {
                const uint32_t *sd2 = nullptr, *data2 = nullptr;
                QMetaPriv pj;
                int off2 = 0;
                if (parse_meta(chain[(size_t)j], sd2, data2, pj, off2)) base += pj.methodCount;
            }
            for (int k = 0; k < p.methodCount; ++k) {
                const uint32_t *m = data + p.methodData + k * 6;
                uint32_t noff = sd[2 * m[0]], nlen = sd[2 * m[0] + 1];
                // Allow zero- and one-argument signals. For QQuickMouseArea clicked
                // the single QQuickMouseEvent* argument is passed as nullptr; the
                // QML header handler does not use it.
                if (nlen > (1u << 20) || m[1] > 1) continue;
                if (std::string((const char *)sd + noff, nlen) == tok[2] &&
                    (m[4] & 0x0c) != 0x04) {
                    found = k; absIndex = base + k; break;
                }
            }
        }
        if (found < 0) return "{\"ok\":false,\"error\":\"no zero-argument invokable method in the object's chain\"}";
        unsigned char resultBuf[128] = {};
        void *argv[2] = {resultBuf, nullptr};
        int cr = 0;
        bool ok = gui_metacall(obj, absIndex, argv, &cr);
        return "{\"ok\":" + std::string(ok ? "true" : "false") +
               ",\"class\":" + jstr(nodes[(size_t)nodeId].cls) +
               ",\"method\":" + jstr(tok[2]) +
               ",\"absoluteIndex\":" + std::to_string(absIndex) +
               ",\"callResult\":" + std::to_string(cr) + "}";
    }
    if (line.rfind("emit0 ", 0) == 0) {
        QtApi api = qt_api();
        if (!api.ok) return "{\"ok\":false,\"error\":\"Qt exports not resolved\"}";
        std::vector<std::string> tok;
        size_t start = 0;
        while (start <= line.size()) {
            size_t end = line.find(' ', start);
            if (end == std::string::npos) end = line.size();
            if (end > start) tok.push_back(line.substr(start, end - start));
            start = end + 1;
            if (end == line.size()) break;
        }
        if (tok.size() != 3) return "{\"ok\":false,\"error\":\"usage: emit0 <node> <signal>\"}";
        int nodeId = -1;
        try { nodeId = std::stoi(tok[1]); } catch (...) { nodeId = -1; }
        std::vector<Node> nodes;
        if (!build_tree(api, nodes)) return "{\"ok\":false,\"error\":\"no tree\"}";
        if (nodeId < 0 || nodeId >= (int)nodes.size()) return "{\"ok\":false,\"error\":\"bad node index\"}";
        void *obj = nodes[(size_t)nodeId].ptr;
        const void *meta = virtual_meta(obj);
        const uint32_t *sd0 = nullptr, *data0 = nullptr;
        QMetaPriv p0;
        int dataOff = 0;
        if (!meta || !parse_meta(meta, sd0, data0, p0, dataOff))
            return "{\"ok\":false,\"error\":\"no valid meta layout\"}";
        std::vector<const void *> chain;
        for (const void *cur = meta; cur && chain.size() < 64; cur = super_meta(cur, dataOff))
            chain.push_back(cur);
        int found = -1, absIndex = 0;
        for (int i = 0; i < (int)chain.size() && found < 0; ++i) {
            const uint32_t *sd = nullptr, *data = nullptr;
            QMetaPriv p;
            int off = 0;
            if (!parse_meta(chain[(size_t)i], sd, data, p, off)) continue;
            int base = 0;
            for (int j = i + 1; j < (int)chain.size(); ++j) {
                const uint32_t *sd2 = nullptr, *data2 = nullptr;
                QMetaPriv pj;
                int off2 = 0;
                if (parse_meta(chain[(size_t)j], sd2, data2, pj, off2)) base += pj.methodCount;
            }
            for (int k = 0; k < p.methodCount; ++k) {
                const uint32_t *m = data + p.methodData + k * 6;
                uint32_t noff = sd[2 * m[0]], nlen = sd[2 * m[0] + 1];
                if (nlen > (1u << 20) || m[1] != 0) continue;
                if (std::string((const char *)sd + noff, nlen) == tok[2] &&
                    (m[4] & 0x0c) == 0x04) {
                    found = k; absIndex = base + k; break;
                }
            }
        }
        if (found < 0) return "{\"ok\":false,\"error\":\"no zero-argument signal in the object's chain\"}";
        alignas(16) unsigned char dummyEvent[512] = {};
        void *argv[1] = {dummyEvent};
        int cr = 0;
        bool ok = gui_metacall(obj, absIndex, argv, &cr);
        return "{\"ok\":" + std::string(ok ? "true" : "false") +
               ",\"class\":" + jstr(nodes[(size_t)nodeId].cls) +
               ",\"signal\":" + jstr(tok[2]) +
               ",\"absoluteIndex\":" + std::to_string(absIndex) +
               ",\"callResult\":" + std::to_string(cr) + "}";
    }
    if (line.rfind("syncrotate ", 0) == 0) {
        QtApi api = qt_api();
        if (!api.ok) return "{\"ok\":false,\"error\":\"Qt exports not resolved\"}";
        std::vector<std::string> tok;
        size_t start = 0;
        while (start <= line.size()) {
            size_t end = line.find(' ', start);
            if (end == std::string::npos) end = line.size();
            if (end > start) tok.push_back(line.substr(start, end - start));
            start = end + 1;
            if (end == line.size()) break;
        }
        if (tok.size() != 5) return "{\"ok\":false,\"error\":\"usage: syncrotate <addr> <axis> <deg> <s|i>\"}";
        unsigned long long addr = 0;
        try { addr = std::stoull(tok[1], nullptr, 0); } catch (...) { addr = 0; }
        if (!addr || !readable_memory((void *)(uintptr_t)addr, 8))
            return "{\"ok\":false,\"error\":\"bad address\"}";
        void *obj = (void *)(uintptr_t)addr;
        const void *meta = virtual_meta(obj);
        const uint32_t *sd = nullptr, *data = nullptr;
        QMetaPriv p;
        int dataOff = 0;
        if (!meta || !parse_meta(meta, sd, data, p, dataOff))
            return "{\"ok\":false,\"error\":\"no valid meta layout\"}";
        int offset = 0;
        for (const void *sm = super_meta(meta, dataOff); sm; ) {
            const uint32_t *ssd = nullptr, *sdata = nullptr; QMetaPriv spv; int soff = 0;
            if (!parse_meta(sm, ssd, sdata, spv, soff)) break;
            offset += spv.methodCount;
            sm = super_meta(sm, dataOff);
        }
        int found = -1;
        for (int i = 0; i < p.methodCount; ++i) {
            const uint32_t *m = data + p.methodData + i * 6;
            uint32_t noff = sd[2 * m[0]], nlen = sd[2 * m[0] + 1];
            if (nlen > (1u << 20)) continue;
            if (std::string((const char *)sd + noff, nlen) == "syncRotate" && m[1] == 2) {
                found = i; break;
            }
        }
        if (found < 0) return "{\"ok\":false,\"error\":\"syncRotate(QVariant,QVariant) not found\"}";
        alignas(16) unsigned char axisVar[128] = {};
        alignas(16) unsigned char degVar[128] = {};
        typedef void (*CtorQStringFn)(void *, const void *);
        typedef void (*CtorIntFn)(void *, int);
        typedef void (*CtorDoubleFn)(void *, double);
        if (tok[4] == "s") {
            QStringLite q = make_qstring_utf8(tok[2]);
            CtorQStringFn ctor = (CtorQStringFn)resolve(
                "Qt6Core.dll", "??0QVariant@@QEAA@AEBVQString@@@Z");
            if (!ctor) return "{\"ok\":false,\"error\":\"QVariant(QString) ctor missing\"}";
            ctor(axisVar, &q);
        } else {
            CtorIntFn ctor = (CtorIntFn)resolve("Qt6Core.dll", "??0QVariant@@QEAA@H@Z");
            if (!ctor) return "{\"ok\":false,\"error\":\"QVariant(int) ctor missing\"}";
            int axis = 0;
            try { axis = std::stoi(tok[2]); } catch (...) { axis = 0; }
            ctor(axisVar, axis);
        }
        CtorDoubleFn ctorD = (CtorDoubleFn)resolve("Qt6Core.dll", "??0QVariant@@QEAA@N@Z");
        if (!ctorD) return "{\"ok\":false,\"error\":\"QVariant(double) ctor missing\"}";
        double deg = 0;
        parse_double_locale(tok[3], deg);
        ctorD(degVar, deg);
        void *argv[3] = {nullptr, axisVar, degVar};
        int cr = 0;
        bool ok = gui_metacall(obj, offset + found, argv, &cr);
        return "{\"ok\":" + std::string(ok ? "true" : "false") +
               ",\"axis\":" + jstr(tok[2]) + ",\"axisMode\":" + jstr(tok[4]) +
               ",\"deg\":" + jstr(tok[3]) +
               ",\"absoluteIndex\":" + std::to_string(offset + found) +
               ",\"callResult\":" + std::to_string(cr) + "}";
    }
    if (line.rfind("emitclick ", 0) == 0) {
        QtApi api = qt_api();
        if (!api.ok) return "{\"ok\":false,\"error\":\"Qt exports not resolved\"}";
        int nodeId = -1;
        try { nodeId = std::stoi(line.substr(10)); } catch (...) { nodeId = -1; }
        std::vector<Node> nodes;
        if (!build_tree(api, nodes)) return "{\"ok\":false,\"error\":\"no tree\"}";
        if (nodeId < 0 || nodeId >= (int)nodes.size()) return "{\"ok\":false,\"error\":\"bad node index\"}";
        void *obj = nodes[(size_t)nodeId].ptr;
        const void *meta = virtual_meta(obj);
        const uint32_t *sd0 = nullptr, *data0 = nullptr;
        QMetaPriv p0; int dataOff = 0;
        if (!meta || !parse_meta(meta, sd0, data0, p0, dataOff))
            return "{\"ok\":false,\"error\":\"no valid meta layout\"}";
        std::vector<const void *> chain;
        for (const void *cur = meta; cur && chain.size() < 64; cur = super_meta(cur, dataOff)) chain.push_back(cur);
        int found = -1, absIndex = 0;
        for (int i = 0; i < (int)chain.size() && found < 0; ++i) {
            const uint32_t *sd = nullptr, *data = nullptr; QMetaPriv pr; int off = 0;
            if (!parse_meta(chain[(size_t)i], sd, data, pr, off)) continue;
            int base = 0;
            for (int j = i + 1; j < (int)chain.size(); ++j) {
                const uint32_t *sd2 = nullptr, *data2 = nullptr; QMetaPriv pj; int off2 = 0;
                if (parse_meta(chain[(size_t)j], sd2, data2, pj, off2)) base += pj.methodCount;
            }
            for (int k = 0; k < pr.methodCount; ++k) {
                const uint32_t *m = data + pr.methodData + k * 6;
                uint32_t noff = sd[2 * m[0]], nlen = sd[2 * m[0] + 1];
                if (nlen > (1u << 20) || m[1] > 2) continue;
                if (std::string((const char *)sd + noff, nlen) == "clicked" &&
                    (m[4] & 0x0c) == 0x04) { found = k; absIndex = base + k; break; }
            }
        }
        if (found < 0) return "{\"ok\":false,\"error\":\"clicked signal not found\"}";
        alignas(16) unsigned char dummyEvent[512] = {};
        void *argv[2] = {nullptr, dummyEvent};
        int cr = 0;
        bool ok = gui_metacall(obj, absIndex, argv, &cr);
        return "{\"ok\":" + std::string(ok ? "true" : "false") +
               ",\"class\":" + jstr(nodes[(size_t)nodeId].cls) +
               ",\"signal\":\"clicked\",\"absoluteIndex\":" + std::to_string(absIndex) +
               ",\"callResult\":" + std::to_string(cr) + "}";
    }
    if (line.rfind("grabimage ", 0) == 0) {
        // grabimage <qobject address> <zero-arg QImage-returning method> <png path>
        size_t p1 = line.find(' ', 10);
        size_t p2 = (p1 == std::string::npos) ? std::string::npos : line.find(' ', p1 + 1);
        if (p1 == std::string::npos || p2 == std::string::npos)
            return "{\"ok\":false,\"error\":\"usage: grabimage <addr> <method> <png path>\"}";
        std::string addrText = line.substr(10, p1 - 10);
        std::string method = line.substr(p1 + 1, p2 - p1 - 1);
        std::string path = line.substr(p2 + 1);
        unsigned long long addr = 0;
        try { addr = std::stoull(addrText, nullptr, 0); } catch (...) { addr = 0; }
        if (!addr || !readable_memory((void *)(uintptr_t)addr, 8))
            return "{\"ok\":false,\"error\":\"bad object address\"}";
        void *obj = (void *)(uintptr_t)addr;
        int idx = 0;
        uint32_t flags = 0;
        if (!find_method_abs(obj, method.c_str(), 0, idx, flags))
            return "{\"ok\":false,\"error\":\"zero-arg method not found\"}";
        alignas(16) unsigned char imageBuf[128] = {};
        void *argv[1] = {imageBuf};
        int cr = 0;
        if (!gui_metacall(obj, idx, argv, &cr))
            return "{\"ok\":false,\"error\":\"GUI image invocation failed\"}";
        typedef bool (*IsNullFn)(const void *);
        typedef int (*DimFn)(const void *);
        IsNullFn isNull = (IsNullFn)resolve("Qt6Gui.dll", "?isNull@QImage@@QEBA_NXZ");
        DimFn width = (DimFn)resolve("Qt6Gui.dll", "?width@QImage@@QEBAHXZ");
        DimFn height = (DimFn)resolve("Qt6Gui.dll", "?height@QImage@@QEBAHXZ");
        int w = width ? width(imageBuf) : -1;
        int h = height ? height(imageBuf) : -1;
        bool nullImage = isNull ? isNull(imageBuf) : (w <= 0 || h <= 0);
        if (nullImage)
            return "{\"ok\":false,\"error\":\"QImage is null\",\"width\":" + std::to_string(w) +
                   ",\"height\":" + std::to_string(h) + "}";
        QStringLite qpath = make_qstring_utf8(path);
        typedef bool (*SaveFn)(const void *, const void *, const char *, int);
        SaveFn save = (SaveFn)resolve("Qt6Gui.dll", "?save@QImage@@QEBA_NAEBVQString@@PEBDH@Z");
        if (!save) return "{\"ok\":false,\"error\":\"QImage::save export missing\"}";
        bool saved = save(imageBuf, &qpath, "PNG", -1);
        return "{\"ok\":true,\"saved\":" + std::string(saved ? "true" : "false") +
               ",\"width\":" + std::to_string(w) + ",\"height\":" + std::to_string(h) +
               ",\"method\":" + jstr(method) + ",\"path\":" + jstr(path) +
               ",\"callResult\":" + std::to_string(cr) + "}";
    }
    if (line.rfind("qvisible ", 0) == 0) {
        size_t sp = line.find(' ', 9);
        std::string addrText = (sp == std::string::npos) ? line.substr(9) : line.substr(9, sp - 9);
        std::string kind = (sp == std::string::npos) ? "item" : line.substr(sp + 1);
        unsigned long long addr = 0;
        try { addr = std::stoull(addrText, nullptr, 0); } catch (...) { addr = 0; }
        if (!addr || !readable_memory((void *)(uintptr_t)addr, 8))
            return "{\"ok\":false,\"error\":\"bad object address\"}";
        typedef bool (*VisFn)(const void *);
        VisFn fn = nullptr;
        if (kind == "window") {
            fn = (VisFn)resolve("Qt6Gui.dll", "?isVisible@QWindow@@QEBA_NXZ");
        } else {
            fn = (VisFn)resolve("Qt6Quick.dll", "?isVisible@QQuickItem@@QEBA_NXZ");
        }
        if (!fn) return "{\"ok\":false,\"error\":\"isVisible export missing\"}";
        return "{\"ok\":true,\"kind\":" + jstr(kind) + ",\"visible\":" +
               (fn((void *)(uintptr_t)addr) ? "true" : "false") + "}";
    }
    if (line.rfind("setpoint ", 0) == 0) {
        // setpoint <AppGlobal address> x y z nx ny nz [true|false]
        std::vector<std::string> tok;
        size_t start = 9;
        while (start <= line.size()) {
            size_t end = line.find(' ', start);
            if (end == std::string::npos) end = line.size();
            if (end > start) tok.push_back(line.substr(start, end - start));
            start = end + 1;
            if (end == line.size()) break;
        }
        if (tok.size() != 8)
            return "{\"ok\":false,\"error\":\"usage: setpoint <addr> x y z nx ny nz lock\"}";
        unsigned long long addr = 0;
        try { addr = std::stoull(tok[0], nullptr, 0); } catch (...) { addr = 0; }
        if (!addr || !readable_memory((void *)(uintptr_t)addr, 8))
            return "{\"ok\":false,\"error\":\"bad AppGlobal address\"}";
        float pos[3] = {}, nor[3] = {};
        for (int i = 0; i < 3; ++i) {
            if (!parse_float_locale(tok[1 + i], pos[i]) ||
                !parse_float_locale(tok[4 + i], nor[i]))
                return "{\"ok\":false,\"error\":\"bad vector component\"}";
        }
        bool lock = (tok[7] == "true" || tok[7] == "1");
        int idx = 0; uint32_t flags = 0;
        if (!find_method_abs((void *)(uintptr_t)addr, "setPoint", 3, idx, flags))
            return "{\"ok\":false,\"error\":\"setPoint(QVector3D,QVector3D,bool) not found\"}";
        void *argv[4] = {nullptr, pos, nor, &lock};
        int cr = 0;
        bool ok = gui_metacall((void *)(uintptr_t)addr, idx, argv, &cr);
        return "{\"ok\":" + std::string(ok ? "true" : "false") +
               ",\"callResult\":" + std::to_string(cr) + "}";
    }
    if (line.rfind("setvec3 ", 0) == 0) {
        // setvec3 <object address> <property name> x y z
        std::vector<std::string> tok;
        size_t start = 8;
        while (start <= line.size()) {
            size_t end = line.find(' ', start);
            if (end == std::string::npos) end = line.size();
            if (end > start) tok.push_back(line.substr(start, end - start));
            start = end + 1;
            if (end == line.size()) break;
        }
        if (tok.size() != 5)
            return "{\"ok\":false,\"error\":\"usage: setvec3 <addr> <prop> x y z\"}";
        unsigned long long addr = 0;
        try { addr = std::stoull(tok[0], nullptr, 0); } catch (...) { addr = 0; }
        if (!addr || !readable_memory((void *)(uintptr_t)addr, 8))
            return "{\"ok\":false,\"error\":\"bad address\"}";
        void *obj = (void *)(uintptr_t)addr;
        const void *meta = virtual_meta(obj);
        const uint32_t *sd = nullptr, *data = nullptr; QMetaPriv p; int dataOff = 0;
        if (!meta || !parse_meta(meta, sd, data, p, dataOff))
            return "{\"ok\":false,\"error\":\"no valid meta layout\"}";
        int offset = 0; const void *sm = super_meta(meta, dataOff);
        for (int guard = 0; sm && guard < 64; ++guard) {
            const uint32_t *ssd = nullptr, *sdata = nullptr; QMetaPriv spv; int soff = 0;
            if (!parse_meta(sm, ssd, sdata, spv, soff)) break;
            offset += spv.propertyCount;
            sm = super_meta(sm, dataOff);
        }
        int found = -1;
        for (int i = 0; i < p.propertyCount; ++i) {
            const uint32_t *pr = data + p.propertyData + i * 5;
            uint32_t off = sd[2 * pr[0]], len = sd[2 * pr[0] + 1];
            if (len < (1u << 20) && std::string((const char *)sd + off, len) == tok[1]) {
                found = i; break;
            }
        }
        if (found < 0) return "{\"ok\":false,\"error\":\"property not found\"}";
        float vec[3] = {};
        for (int i = 0; i < 3; ++i) {
            if (!parse_float_locale(tok[2 + i], vec[i]))
                return "{\"ok\":false,\"error\":\"bad vector component\"}";
        }
        void *argv[1] = {vec};
        int cr = 0;
        bool ok = gui_metacall_call(obj, 2, offset + found, argv, &cr);
        return "{\"ok\":" + std::string(ok ? "true" : "false") +
               ",\"callResult\":" + std::to_string(cr) + "}";
    }
    if (line.rfind("osgtree ", 0) == 0) {
        std::vector<std::string> tok;
        size_t start = 0;
        while (start <= line.size()) {
            size_t end = line.find(' ', start);
            if (end == std::string::npos) end = line.size();
            if (end > start) tok.push_back(line.substr(start, end - start));
            start = end + 1;
            if (end == line.size()) break;
        }
        if (tok.size() < 3) return "{\"ok\":false,\"error\":\"usage: osgtree <addr> <depth>\"}";
        unsigned long long rootAddr = 0;
        int maxDepth = 4;
        try { rootAddr = std::stoull(tok[1], nullptr, 0); maxDepth = std::stoi(tok[2]); } catch (...) {}
        if (!rootAddr || !readable_memory((void *)(uintptr_t)rootAddr, 8))
            return "{\"ok\":false,\"error\":\"bad root address\"}";
        HMODULE osg = GetModuleHandleA("osg161-osg.dll");
        if (!osg) osg = LoadLibraryA("osg161-osg.dll");
        if (!osg) return "{\"ok\":false,\"error\":\"osg161-osg.dll not loaded\"}";
        typedef unsigned int (*NumFn)(const void *);
        typedef const void *(*ChildFn)(const void *, unsigned int);
        typedef const char *(*ClassFn)(const void *);
        NumFn num = (NumFn)GetProcAddress(osg, "?getNumChildren@Group@osg@@UEBAIXZ");
        ChildFn child = (ChildFn)GetProcAddress(osg, "?getChild@Group@osg@@QEBAPEBVNode@2@I@Z");
        ClassFn cls = (ClassFn)GetProcAddress(osg, "?className@Node@osg@@UEBAPEBDXZ");
        if (!num || !child) return "{\"ok\":false,\"error\":\"OSG child symbols missing\"}";
        struct ONode { const void *ptr; int depth; int parent; unsigned children; };
        std::vector<ONode> outNodes;
        outNodes.push_back({(const void *)(uintptr_t)rootAddr, 0, -1, 0});
        for (size_t i = 0; i < outNodes.size() && outNodes.size() < 2048; ++i) {
            if (outNodes[i].depth >= maxDepth) continue;
            unsigned n = num(outNodes[i].ptr);
            outNodes[i].children = n;
            if (n > 1000) n = 1000;
            for (unsigned j = 0; j < n && outNodes.size() < 2048; ++j) {
                const void *c = child(outNodes[i].ptr, j);
                if (c && readable_memory(c, 8))
                    outNodes.push_back({c, outNodes[i].depth + 1, (int)i, 0});
            }
        }
        std::string json = "{\"ok\":true,\"count\":" + std::to_string(outNodes.size()) + ",\"nodes\":[";
        for (size_t i = 0; i < outNodes.size(); ++i) {
            if (i) json += ",";
            json += "{\"id\":" + std::to_string(i) +
                    ",\"parent\":" + std::to_string(outNodes[i].parent) +
                    ",\"depth\":" + std::to_string(outNodes[i].depth) +
                    ",\"address\":" + jstr(hexval((unsigned long long)(uintptr_t)outNodes[i].ptr)) +
                    ",\"children\":" + std::to_string(outNodes[i].children) +
                    ",\"class\":" + jstr(cls ? std::string(cls(outNodes[i].ptr) ? cls(outNodes[i].ptr) : "") : "") +
                    "}";
        }
        json += "]}";
        return json;
    }
    if (line.rfind("osgnum ", 0) == 0) {
        unsigned long long addr = 0;
        try { addr = std::stoull(line.substr(7), nullptr, 0); } catch (...) { addr = 0; }
        if (!addr || !readable_memory((void *)(uintptr_t)addr, 8))
            return "{\"ok\":false,\"error\":\"bad node address\"}";
        HMODULE osg = GetModuleHandleA("osg161-osg.dll");
        if (!osg) osg = LoadLibraryA("osg161-osg.dll");
        if (!osg) return "{\"ok\":false,\"error\":\"osg161-osg.dll not loaded\"}";
        typedef unsigned int (*NumFn)(const void *);
        NumFn num = (NumFn)GetProcAddress(osg, "?getNumChildren@Group@osg@@UEBAIXZ");
        if (!num) return "{\"ok\":false,\"error\":\"getNumChildren not exported\"}";
        unsigned int n = num((const void *)(uintptr_t)addr);
        return "{\"ok\":true,\"children\":" + std::to_string(n) + "}";
    }
    if (line.rfind("qmlctxprop ", 0) == 0) {
        std::vector<std::string> tok;
        size_t start = 0;
        while (start <= line.size()) {
            size_t end = line.find(' ', start);
            if (end == std::string::npos) end = line.size();
            if (end > start) tok.push_back(line.substr(start, end - start));
            start = end + 1;
            if (end == line.size()) break;
        }
        if (tok.size() < 3) return "{\"ok\":false,\"error\":\"usage: qmlctxprop <obj addr> <name>\"}";
        unsigned long long addr = 0;
        try { addr = std::stoull(tok[1], nullptr, 0); } catch (...) { addr = 0; }
        if (!addr || !readable_memory((void *)(uintptr_t)addr, 8))
            return "{\"ok\":false,\"error\":\"bad object address\"}";
        HMODULE qml = GetModuleHandleA("Qt6Qml.dll");
        if (!qml) qml = LoadLibraryA("Qt6Qml.dll");
        if (!qml) return "{\"ok\":false,\"error\":\"Qt6Qml.dll not loaded\"}";
        HMODULE core = GetModuleHandleA("Qt6Core.dll");
        typedef void *(*QmlContextFn)(const void *);
        // MSVC x64: for a non-static member returning a non-trivial object,
        // `this` is the first argument and the hidden return buffer is second.
        typedef void (__attribute__((ms_abi)) *ContextPropFn)(const void *, void *, const void *);
        typedef void (*QVariantCtorFn)(void *);
        typedef const char *(*TypeNameFn)(const void *);
        typedef const void *(*ConstDataFn)(const void *);
        QmlContextFn qmlContext = (QmlContextFn)GetProcAddress(qml, "?qmlContext@@YAPEAVQQmlContext@@PEBVQObject@@@Z");
        ContextPropFn contextProperty = (ContextPropFn)GetProcAddress(
            qml, "?contextProperty@QQmlContext@@QEBA?AVQVariant@@AEBVQString@@@Z");
        QVariantCtorFn qvCtor = (QVariantCtorFn)GetProcAddress(core, "??0QVariant@@QEAA@XZ");
        TypeNameFn typeName = (TypeNameFn)GetProcAddress(core, "?typeName@QVariant@@QEBAPEBDXZ");
        ConstDataFn constData = (ConstDataFn)GetProcAddress(core, "?constData@QVariant@@QEBAPEBXXZ");
        if (!qmlContext || !contextProperty)
            return "{\"ok\":false,\"error\":\"QML context symbols missing\"}";
        void *ctx = qmlContext((const void *)(uintptr_t)addr);
        if (!ctx) return "{\"ok\":false,\"error\":\"qmlContext returned null\"}";
        QStringLite name = make_qstring_utf8(tok[2]);
        alignas(16) unsigned char qv[128] = {};
        if (qvCtor) qvCtor(qv);
        contextProperty(ctx, qv, &name);
        const char *tn = typeName ? typeName(qv) : "";
        const void *data = constData ? constData(qv) : nullptr;
        unsigned long long val = 0;
        if (data && readable_memory(data, 8)) std::memcpy(&val, data, 8);
        return "{\"ok\":true,\"type\":" + jstr(tn ? tn : "") +
               ",\"value\":" + jstr(hexval(val)) +
               ",\"context\":" + jstr(hexval((unsigned long long)(uintptr_t)ctx)) + "}";
    }
    if (line.rfind("qmleval ", 0) == 0) {
        std::vector<std::string> tok;
        size_t start = 0;
        while (start <= line.size()) {
            size_t end = line.find(' ', start);
            if (end == std::string::npos) end = line.size();
            if (end > start) tok.push_back(line.substr(start, end - start));
            start = end + 1;
            if (end == line.size()) break;
        }
        if (tok.size() < 3) return "{\"ok\":false,\"error\":\"usage: qmleval <obj addr> <js>\"}";
        unsigned long long addr = 0;
        try { addr = std::stoull(tok[1], nullptr, 0); } catch (...) { addr = 0; }
        if (!addr || !readable_memory((void *)(uintptr_t)addr, 8))
            return "{\"ok\":false,\"error\":\"bad object address\"}";
        HMODULE qml = GetModuleHandleA("Qt6Qml.dll");
        if (!qml) qml = LoadLibraryA("Qt6Qml.dll");
        if (!qml) return "{\"ok\":false,\"error\":\"Qt6Qml.dll not loaded\"}";
        typedef void *(*EngineFn)(const void *);
        typedef void (__attribute__((ms_abi)) *EvalFn)(
            const void *, void *, const QStringLite *, const QStringLite *, int, void *);
        typedef void *(*ToQObjectFn)(const void *);
        typedef void (__attribute__((ms_abi)) *ToStringFn)(const void *, void *);
        EngineFn getEngine = (EngineFn)GetProcAddress(qml, "?qmlEngine@@YAPEAVQQmlEngine@@PEBVQObject@@@Z");
        EvalFn evaluate = (EvalFn)GetProcAddress(qml,
            "?evaluate@QJSEngine@@QEAA?AVQJSValue@@AEBVQString@@0HPEAV?$QList@VQString@@@@@Z");
        ToQObjectFn toQObject = (ToQObjectFn)GetProcAddress(qml, "?toQObject@QJSValue@@QEBAPEAVQObject@@XZ");
        ToStringFn toString = (ToStringFn)GetProcAddress(qml, "?toString@QJSValue@@QEBA?AVQString@@XZ");
        if (!getEngine || !evaluate || !toQObject)
            return "{\"ok\":false,\"error\":\"QML eval symbols missing\"}";
        void *engine = getEngine((const void *)(uintptr_t)addr);
        if (!engine) return "{\"ok\":false,\"error\":\"qmlEngine returned null\"}";
        std::string expr = tok[2];
        for (size_t i = 3; i < tok.size(); ++i) expr += " " + tok[i];
        QStringLite exprQ = make_qstring_utf8(expr);
        QStringLite fileQ = make_qstring_utf8("<pws-bridge>");
        alignas(16) unsigned char qjs[128] = {};
        evaluate(engine, qjs, &exprQ, &fileQ, 1, nullptr);
        void *obj = toQObject(qjs);
        QStringLite outQ = {};
        if (toString) toString(qjs, &outQ);
        return "{\"ok\":true,\"qjsvalue\":" + jstr(hexval((unsigned long long)(uintptr_t)qjs)) +
               ",\"object\":" + jstr(hexval((unsigned long long)(uintptr_t)obj)) +
               ",\"string\":" + jstr(toString ? utf16_to_utf8(outQ.ptr, outQ.size) : std::string()) +
               ",\"expression\":" + jstr(expr) + "}";
    }
    if (line.rfind("qmlexpr ", 0) == 0) {
        std::vector<std::string> tok;
        size_t start = 0;
        while (start <= line.size()) {
            size_t end = line.find(' ', start);
            if (end == std::string::npos) end = line.size();
            if (end > start) tok.push_back(line.substr(start, end - start));
            start = end + 1;
            if (end == line.size()) break;
        }
        if (tok.size() < 3) return "{\"ok\":false,\"error\":\"usage: qmlexpr <obj addr> <js>\"}";
        unsigned long long addr = 0;
        try { addr = std::stoull(tok[1], nullptr, 0); } catch (...) { addr = 0; }
        if (!addr || !readable_memory((void *)(uintptr_t)addr, 8))
            return "{\"ok\":false,\"error\":\"bad object address\"}";
        HMODULE qml = GetModuleHandleA("Qt6Qml.dll");
        if (!qml) qml = LoadLibraryA("Qt6Qml.dll");
        if (!qml) return "{\"ok\":false,\"error\":\"Qt6Qml.dll not loaded\"}";
        HMODULE core = GetModuleHandleA("Qt6Core.dll");
        typedef void *(*QmlContextFn)(const void *);
        typedef void (__attribute__((ms_abi)) *ExprCtorFn)(
            void *, void *, void *, const QStringLite *, const QStringLite *);
        typedef void (__attribute__((ms_abi)) *ExprEvalFn)(const void *, void *, bool *);
        typedef const char *(*TypeNameFn)(const void *);
        typedef const void *(*ConstDataFn)(const void *);
        typedef void (*QVariantCtorFn)(void *);
        QmlContextFn qmlContext = (QmlContextFn)GetProcAddress(qml, "?qmlContext@@YAPEAVQQmlContext@@PEBVQObject@@@Z");
        ExprCtorFn exprCtor = (ExprCtorFn)GetProcAddress(qml,
            "??0QQmlExpression@@QEAA@PEAVQQmlContext@@PEAVQObject@@AEBVQString@@1@Z");
        ExprEvalFn exprEval = (ExprEvalFn)GetProcAddress(qml, "?evaluate@QQmlExpression@@QEAA?AVQVariant@@PEA_N@Z");
        TypeNameFn typeName = (TypeNameFn)GetProcAddress(core, "?typeName@QVariant@@QEBAPEBDXZ");
        ConstDataFn constData = (ConstDataFn)GetProcAddress(core, "?constData@QVariant@@QEBAPEBXXZ");
        QVariantCtorFn qvCtor = (QVariantCtorFn)GetProcAddress(core, "??0QVariant@@QEAA@XZ");
        if (!qmlContext || !exprCtor || !exprEval)
            return "{\"ok\":false,\"error\":\"QQmlExpression symbols missing\"}";
        void *ctx = qmlContext((const void *)(uintptr_t)addr);
        if (!ctx) return "{\"ok\":false,\"error\":\"qmlContext returned null\"}";
        std::string expr = tok[2];
        for (size_t i = 3; i < tok.size(); ++i) expr += " " + tok[i];
        QStringLite exprQ = make_qstring_utf8(expr);
        QStringLite fileQ = make_qstring_utf8("<pws-bridge>");
        alignas(16) unsigned char obj[512] = {};
        exprCtor(obj, ctx, (void *)(uintptr_t)addr, &exprQ, &fileQ);
        if (expr == "__ctor__") return "{\"ok\":true,\"constructed\":true}";
        alignas(16) unsigned char qv[128] = {};
        if (qvCtor) qvCtor(qv);
        bool isUndef = false;
        exprEval(obj, qv, &isUndef);
        const char *tn = typeName ? typeName(qv) : "";
        const void *data = constData ? constData(qv) : nullptr;
        unsigned long long val = 0;
        if (data && readable_memory(data, 8)) std::memcpy(&val, data, 8);
        return "{\"ok\":true,\"type\":" + jstr(tn ? tn : "") +
               ",\"value\":" + jstr(hexval(val)) +
               ",\"undefined\":" + std::string(isUndef ? "true" : "false") +
               ",\"expression\":" + jstr(expr) + "}";
    }
    if (line.rfind("qmlingleton ", 0) == 0) {
        std::vector<std::string> tok;
        size_t start = 0;
        while (start <= line.size()) {
            size_t end = line.find(' ', start);
            if (end == std::string::npos) end = line.size();
            if (end > start) tok.push_back(line.substr(start, end - start));
            start = end + 1;
            if (end == line.size()) break;
        }
        if (tok.size() < 4)
            return "{\"ok\":false,\"error\":\"usage: qmlingleton <obj addr> <uri> <typeName>\"}";
        unsigned long long addr = 0;
        try { addr = std::stoull(tok[1], nullptr, 0); } catch (...) { addr = 0; }
        if (!addr || !readable_memory((void *)(uintptr_t)addr, 8))
            return "{\"ok\":false,\"error\":\"bad object address\"}";
        HMODULE qml = GetModuleHandleA("Qt6Qml.dll");
        if (!qml) qml = LoadLibraryA("Qt6Qml.dll");
        if (!qml) return "{\"ok\":false,\"error\":\"Qt6Qml.dll not loaded\"}";
        typedef void *(*EngineFn)(const void *);
        typedef int (*TypeIdFn)(const char *, int, int, const char *);
        typedef void (__attribute__((ms_abi)) *SingletonFn)(const void *, void *, int);
        typedef void *(*ToQObjectFn)(const void *);
        typedef void (__attribute__((ms_abi)) *ToStringFn)(const void *, void *);
        EngineFn getEngine = (EngineFn)GetProcAddress(qml, "?qmlEngine@@YAPEAVQQmlEngine@@PEBVQObject@@@Z");
        TypeIdFn typeIdFn = (TypeIdFn)GetProcAddress(qml, "?qmlTypeId@@YAHPEBDHH0@Z");
        SingletonFn singleton = (SingletonFn)GetProcAddress(qml,
            "??$singletonInstance@VQJSValue@@@QQmlEngine@@QEAA?AVQJSValue@@H@Z");
        ToQObjectFn toQObject = (ToQObjectFn)GetProcAddress(qml, "?toQObject@QJSValue@@QEBAPEAVQObject@@XZ");
        ToStringFn toString = (ToStringFn)GetProcAddress(qml, "?toString@QJSValue@@QEBA?AVQString@@XZ");
        if (!getEngine || !typeIdFn || !singleton)
            return "{\"ok\":false,\"error\":\"QML singleton symbols missing\"}";
        void *engine = getEngine((const void *)(uintptr_t)addr);
        if (!engine) return "{\"ok\":false,\"error\":\"qmlEngine returned null\"}";
        std::string uri = tok[2];
        std::string typeName = tok[3];
        int major = -1, minor = -1;
        if (tok.size() >= 6) {
            try { major = std::stoi(tok[4]); minor = std::stoi(tok[5]); } catch (...) {}
        }
        int tid = typeIdFn(uri.c_str(), major, minor, typeName.c_str());
        if (tid < 0) return "{\"ok\":true,\"typeId\":-1,\"uri\":" + jstr(uri) +
                           ",\"typeName\":" + jstr(typeName) + "}";
        alignas(16) unsigned char qjs[128] = {};
        singleton(engine, qjs, tid);
        void *obj = toQObject ? toQObject(qjs) : nullptr;
        QStringLite outQ = {};
        if (toString) toString(qjs, &outQ);
        return "{\"ok\":true,\"typeId\":" + std::to_string(tid) +
               ",\"uri\":" + jstr(uri) + ",\"typeName\":" + jstr(typeName) +
               ",\"object\":" + jstr(hexval((unsigned long long)(uintptr_t)obj)) +
               ",\"string\":" + jstr(toString ? utf16_to_utf8(outQ.ptr, outQ.size) : std::string()) + "}";
    }
    if (line.rfind("callfn_bool ", 0) == 0) {
        std::vector<std::string> tok;
        size_t start = 0;
        while (start <= line.size()) {
            size_t end = line.find(' ', start);
            if (end == std::string::npos) end = line.size();
            if (end > start) tok.push_back(line.substr(start, end - start));
            start = end + 1;
            if (end == line.size()) break;
        }
        if (tok.size() < 3)
            return "{\"ok\":false,\"error\":\"usage: callfn_bool <fn addr> <arg addr>\"}";
        unsigned long long fn = 0, arg = 0;
        try { fn = std::stoull(tok[1], nullptr, 0); arg = std::stoull(tok[2], nullptr, 0); } catch (...) {}
        if (!fn || !readable_memory((void *)(uintptr_t)fn, 1))
            return "{\"ok\":false,\"error\":\"bad function address\"}";
        typedef bool (*Fn)(void *);
        bool res = ((Fn)(uintptr_t)fn)((void *)(uintptr_t)arg);
        return "{\"ok\":true,\"result\":" + std::string(res ? "true" : "false") + "}";
    }
    if (line.rfind("callfn_void_int ", 0) == 0) {
        std::vector<std::string> tok;
        size_t start = 0;
        while (start <= line.size()) {
            size_t end = line.find(' ', start);
            if (end == std::string::npos) end = line.size();
            if (end > start) tok.push_back(line.substr(start, end - start));
            start = end + 1;
            if (end == line.size()) break;
        }
        if (tok.size() < 4)
            return "{\"ok\":false,\"error\":\"usage: callfn_void_int <fn addr> <this> <int>\"}";
        unsigned long long fn = 0, arg = 0; int iv = 0;
        try { fn = std::stoull(tok[1], nullptr, 0); arg = std::stoull(tok[2], nullptr, 0); iv = std::stoi(tok[3]); } catch (...) {}
        if (!fn || !readable_memory((void *)(uintptr_t)fn, 1))
            return "{\"ok\":false,\"error\":\"bad function address\"}";
        typedef void (*Fn)(void *, int);
        ((Fn)(uintptr_t)fn)((void *)(uintptr_t)arg, iv);
        return "{\"ok\":true,\"int\":" + std::to_string(iv) + "}";
    }
    if (line.rfind("osgchild ", 0) == 0) {
        std::vector<std::string> tok;
        size_t start = 0;
        while (start <= line.size()) {
            size_t end = line.find(' ', start);
            if (end == std::string::npos) end = line.size();
            if (end > start) tok.push_back(line.substr(start, end - start));
            start = end + 1;
            if (end == line.size()) break;
        }
        if (tok.size() < 3) return "{\"ok\":false,\"error\":\"usage: osgchild <addr> <index>\"}";
        unsigned long long addr = 0; unsigned int idx = 0;
        try { addr = std::stoull(tok[1], nullptr, 0); idx = (unsigned int)std::stoul(tok[2]); } catch (...) {}
        if (!addr || !readable_memory((void *)(uintptr_t)addr, 8))
            return "{\"ok\":false,\"error\":\"bad node address\"}";
        HMODULE osg = GetModuleHandleA("osg161-osg.dll");
        if (!osg) osg = LoadLibraryA("osg161-osg.dll");
        if (!osg) return "{\"ok\":false,\"error\":\"osg161-osg.dll not loaded\"}";
        typedef const void *(*ChildFn)(const void *, unsigned int);
        ChildFn child = (ChildFn)GetProcAddress(osg, "?getChild@Group@osg@@QEBAPEBVNode@2@I@Z");
        if (!child) return "{\"ok\":false,\"error\":\"getChild not exported\"}";
        const void *c = child((const void *)(uintptr_t)addr, idx);
        return "{\"ok\":true,\"address\":" + jstr(hexval((unsigned long long)(uintptr_t)c)) + "}";
    }
    if (line.rfind("osgbounds ", 0) == 0) {
        unsigned long long addr = 0;
        try { addr = std::stoull(line.substr(10), nullptr, 0); } catch (...) { addr = 0; }
        if (!addr || !readable_memory((void *)(uintptr_t)addr, 8))
            return "{\"ok\":false,\"error\":\"bad scene address\"}";
        HMODULE osg = GetModuleHandleA("osg161-osg.dll");
        if (!osg) osg = LoadLibraryA("osg161-osg.dll");
        if (!osg) return "{\"ok\":false,\"error\":\"osg161-osg.dll not loaded\"}";
        typedef void (*CtorFn)(void *, int);
        typedef void (*AcceptFn)(void *, void *);
        typedef void *(*GetBoxFn)(void *);
        CtorFn ctor = (CtorFn)GetProcAddress(osg,
            "??0ComputeBoundsVisitor@osg@@QEAA@W4TraversalMode@NodeVisitor@1@@Z");
        AcceptFn accept = (AcceptFn)GetProcAddress(osg,
            "?accept@Group@osg@@UEAAXAEAVNodeVisitor@2@@Z");
        GetBoxFn getBox = (GetBoxFn)GetProcAddress(osg,
            "?getBoundingBox@ComputeBoundsVisitor@osg@@QEAAAEAV?$BoundingBoxImpl@VVec3f@osg@@@2@XZ");
        if (!ctor || !accept || !getBox)
            return "{\"ok\":false,\"error\":\"OSG bounds symbols missing\"}";
        alignas(16) unsigned char visitor[2048] = {};
        ctor(visitor, 2); // TRAVERSE_ALL_CHILDREN
        accept((void *)(uintptr_t)addr, visitor);
        void *box = getBox(visitor);
        if (!readable_memory(box, 24))
            return "{\"ok\":false,\"error\":\"invalid bounds pointer\"}";
        float b[6] = {};
        std::memcpy(b, box, 24);
        return "{\"ok\":true,\"min\":[" + jstr(std::to_string(b[0])) + "," +
               jstr(std::to_string(b[1])) + "," + jstr(std::to_string(b[2])) +
               "],\"max\":[" + jstr(std::to_string(b[3])) + "," +
               jstr(std::to_string(b[4])) + "," + jstr(std::to_string(b[5])) + "]}";
    }
    if (line == "windows") {
        QtApi api = qt_api();
        if (!api.ok || !api.topLevelWindows) return "{\"ok\":false,\"error\":\"Qt window API not resolved\"}";
        QListLite wins = {};
        api.topLevelWindows(&wins);
        std::string out = "{\"ok\":true,\"count\":" + std::to_string(wins.size) + ",\"windows\":[";
        if (wins.ptr && wins.size > 0 && wins.size < 1000) {
            void **wa = (void **)wins.ptr;
            for (long long j = 0; j < wins.size; ++j) {
                if (j) out += ",";
                char addr[32];
                std::snprintf(addr, sizeof(addr), "0x%llx", (unsigned long long)(uintptr_t)wa[j]);
                out += "{\"address\":\"" + std::string(addr) + "\",\"class\":" +
                       jstr(class_of(api, wa[j])) + "}";
            }
        }
        out += "]}";
        return out;
    }
    if (line == "hookid") {
        CallTask task;
        task.methodIndex = -1;
        bool invoked = gui_invoke(task);
        return "{\"ok\":" + std::string(invoked ? "true" : "false") +
               ",\"pipe_thread\":" + std::to_string((unsigned long)GetCurrentThreadId()) +
               ",\"callback_thread\":" + std::to_string((unsigned long)task.result) +
               ",\"gui_tid\":" + std::to_string((unsigned long)g_gui_tid) +
               ",\"hwnd\":\"0x" + std::to_string((unsigned long long)(uintptr_t)g_main_hwnd) + "\"}";
    }
    if (line == "vtables") {
        QtApi api = qt_api();
        if (!api.ok) return "{\"ok\":false,\"error\":\"Qt exports not resolved\"}";
        std::vector<Node> nodes;
        if (!build_tree(api, nodes)) return "{\"ok\":false,\"error\":\"no QCoreApplication instance\"}";
        char mb[32];
        std::snprintf(mb, sizeof(mb), "0x%llx", (unsigned long long)(uintptr_t)api.metaObject);
        std::string out = "{\"ok\":true,\"metaObject_export\":\"" + std::string(mb) + "\",\"samples\":[";
        int shown = 0;
        for (size_t i = 0; i < nodes.size() && shown < 40; ++i) {
            if (nodes[i].cls != "QObject") continue;
            if (shown) out += ",";
            ++shown;
            void **vt = *(void ***)nodes[i].ptr;
            out += "{\"id\":" + std::to_string(i) + ",\"slots\":[";
            for (int j = 0; j < 12; ++j) {
                if (j) out += ",";
                char b[32];
                std::snprintf(b, sizeof(b), "\"0x%llx\"", (unsigned long long)(uintptr_t)vt[j]);
                out += b;
            }
            out += "]}";
        }
        out += "]}";
        return out;
    }
    if (line == "quit") return "{\"ok\":true,\"bye\":true}";
    return "{\"ok\":false,\"error\":\"unknown command\"}";
}

static DWORD WINAPI pipe_thread(LPVOID)
{
    Sleep(100);
    wchar_t pipeName[128];
    std::swprintf(pipeName, 128, L"\\\\.\\pipe\\pws_probe_%lu", (unsigned long)GetCurrentProcessId());
    while (!g_stop) {
        HANDLE h = CreateNamedPipeW(
            pipeName, PIPE_ACCESS_DUPLEX,
            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT,
            1, 1 << 20, 1 << 20, 0, nullptr);
        if (h == INVALID_HANDLE_VALUE) {
            Sleep(500);
            continue;
        }
        BOOL connected = ConnectNamedPipe(h, nullptr);
        if (!connected && GetLastError() == ERROR_PIPE_CONNECTED) connected = TRUE;
        if (!connected) {
            CloseHandle(h);
            Sleep(100);
            continue;
        }
        std::string buf;
        char tmp[4096];
        while (!g_stop) {
            DWORD n = 0;
            if (!ReadFile(h, tmp, sizeof(tmp), &n, nullptr) || n == 0) break;
            buf.append(tmp, tmp + n);
            size_t pos;
            while ((pos = buf.find('\n')) != std::string::npos) {
                std::string line = buf.substr(0, pos);
                buf.erase(0, pos + 1);
                while (!line.empty() && (line.back() == '\r' || line.back() == ' ')) line.pop_back();
                if (line.empty()) continue;
                std::string resp = handle_command(line) + "\n";
                DWORD written = 0;
                WriteFile(h, resp.data(), (DWORD)resp.size(), &written, nullptr);
                if (line == "quit") {
                    release_gui_hook();
                    InterlockedExchange(&g_stop, 1);
                    break;
                }
            }
        }
        DisconnectNamedPipe(h);
        CloseHandle(h);
    }
    return 0;
}

BOOL APIENTRY DllMain(HMODULE hModule, DWORD reason, LPVOID)
{
    if (reason == DLL_PROCESS_ATTACH) {
        g_self = hModule;
        DisableThreadLibraryCalls(hModule);
        AddVectoredExceptionHandler(1, crash_dump_veh);
        HANDLE th = CreateThread(nullptr, 0, pipe_thread, nullptr, 0, nullptr);
        if (th) CloseHandle(th);
    }
    return TRUE;
}
