/* Metal resource/transfer/clear/presentation backend. CPU executable code is
 * linked into the app; this file does not generate or translate CPU code. */
#import <Metal/Metal.h>
#import <QuartzCore/CAMetalLayer.h>
#if __has_include(<MetalFX/MTLFXFrameInterpolator.h>)
#import <MetalFX/MetalFX.h>
#define X2_HAVE_METALFX_FI 1
#endif
#import <CommonCrypto/CommonDigest.h>
#include "flight.h"
#include "x2_gpu.h"
void x2_com_contention(uint64_t *ns, uint64_t *waits);   /* x2_com.c */
#include <os/lock.h>
#include <mach/mach_time.h>
#include <mach/mach.h>
#include <malloc/malloc.h>
/* The OS layer's guest memory totals, when it is linked in (weak: the
 * backend does not depend on a particular OS personality). */
extern int x2_win64_heap_stats(uint64_t *bytes, uint64_t *blocks) __attribute__((weak_import));
extern void x2_win64_valloc_stats(uint64_t *reserved, uint64_t *committed, uint64_t *resident) __attribute__((weak_import));
#include "x2/env.h"
#include "x2_bc.h"
#include "x2_depth24.h"
#include "x2_dxbc.h"
#include <stdio.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <time.h>
#include <pthread.h>
#include <stdatomic.h>
#include <string.h>
#include <math.h>
#include <float.h>

static id<MTLDevice> g_device;
static id<MTLCommandQueue> g_queue;
static CAMetalLayer *g_layer;
/* Pipeline and depth states are small; a bounded cache recompiled evicted
 * pipelines every frame once a scene used more than its limit. */
static NSMutableDictionary *g_pipelines;
static NSMutableDictionary *g_depth_states;
static id<MTLRenderPipelineState> g_present_pipeline;
static NSMutableArray *g_active_queries; static unsigned g_active_n;   /* and its count, asked for every draw */
static NSMutableDictionary *g_null_textures;
static NSMutableDictionary *g_null_buffers;   /* one cleared texel per component type */
static NSMutableSet *g_null_traced;
static id<MTLBuffer> g_zero_constants;
static id<MTLSamplerState> g_default_sampler;
static id<MTLBuffer> g_visibility, g_query_marker;
/* Visibility counts: one 8-byte slot per draw while occlusion queries are active. */
enum { VISIBILITY_SLOTS=65536 };
static uint32_t g_visibility_next;
static BOOL g_render_counting;
static _Thread_local char g_error[512];
/* Our Metal wrapper classes declare their properties direct (objc_direct_members):
 * an access is a plain C call the compiler can inline, not objc_msgSend into
 * a synthesized accessor.  The replay hot path reads several per binding and
 * draw; as messages they were about a fifth of the render thread (host
 * sampling, 2026-11-29).  Nothing reaches these properties by selector (KVC,
 * performSelector) or through an untyped id. */
#define X2_DIRECT __attribute__((objc_direct_members))
@class X2MetalVersion;
struct x2_chunk;
X2_DIRECT @interface X2MetalResource : NSObject {
    /* The last SRV view key and its texture (bind_stage): most resources are
     * sampled through one view, so the dictionary below is rarely needed. */
    @public uint64_t lastSrvKey[8];
    @public uint32_t clears;     /* of this resource in g_pending_clears */
    /* The last SRV of a plain color texture (no depth copy, no BC decode),
     * whose storage never changes: the view and shader dimension it was
     * validated for, and the view texture.  A repeat skips validation. */
    @public x2_gpu_texture_view fastView; uint32_t fastExpected; id<MTLTexture> fastTexture;
    /* The last texture-buffer view (buffer_texture_for_view) and its key;
     * cleared with bufferTextures when the buffer is renamed. */
    @public uint64_t bufTexKey; id<MTLTexture> bufTexture;
    /* Replaced versions of a buffer (retire_current), oldest first, linked
     * through X2MetalVersion.next; uid names the resource in its versions;
     * bytes is the CPU address of the current memory (buffer_bytes). */
    @public X2MetalVersion *spareHead; __unsafe_unretained X2MetalVersion *spareTail;
    @public uint64_t uid; uint8_t *bytes;
    /* Constant buffers: when chunk is set, the contents are chunkLength bytes
     * of it at chunkOffset, not the buffer's own memory (use_constants).  The
     * links chain the buffers that use one chunk.  Under g_chunk_lock; chunk,
     * offset and length change on the drawing thread only. */
    @public struct x2_chunk *chunk; uint32_t chunkOffset, chunkLength;
    @public __unsafe_unretained X2MetalResource *chunkNext, *chunkPrev;
    /* Behind the properties of the same names; the per-draw code reads them
     * directly (a strong getter retains and autoreleases). */
    @public id<MTLBuffer> _buffer; id<MTLTexture> _texture; x2_gpu_desc _desc;
    /* What the per-draw code asks of them, without a message per question:
     * length of _buffer, pixel format of _texture. */
    @public NSUInteger bufferLength; MTLPixelFormat pixel;
    /* The last render target view (color_texture_for_view) and its DXGI format. */
    @public uint32_t targetFormat; id<MTLTexture> targetView;
}
@property(nonatomic, strong) id<MTLTexture> lastSrvTexture;
@property(nonatomic, strong) id<MTLBuffer> buffer;
@property(nonatomic, strong) id<MTLTexture> texture;
/* A CPU-readable staging texture can share its texels with this buffer. */
@property(nonatomic, strong) id<MTLBuffer> readbackBuffer;
@property(nonatomic) NSUInteger readbackPitch;
@property(nonatomic) uint64_t readbackWriteFrame;
@property(nonatomic) x2_gpu_desc desc;
/* Guest transfers always use the original BC blocks. Decoded GPU textures
 * belong to the host and are cached by the typed interpretation of a view. */
@property(nonatomic) BOOL bcFallback;
@property(nonatomic, strong) NSMutableArray *bcBlocks;
@property(nonatomic, strong) NSMutableDictionary *bcTextures;
/* Bytes held by the fallback: guest blocks kept in host memory, decoded GPU textures. */
@property(nonatomic) uint64_t bcCpuBytes, bcGpuBytes;
/* Live-memory accounting (mem_add): which X2_MEM_* class and how many bytes
 * of the resource's own Metal storage are counted. */
@property(nonatomic) int memKind;
@property(nonatomic) uint64_t memBytes;
@property(nonatomic) BOOL memCounted;
/* Buffers: bytes each new version allocates.  Constant buffers start at their
 * D3D size and grow when a shader declares more (grow_constants). */
@property(nonatomic) NSUInteger storageLength;
@property(nonatomic) uint64_t contentVersion;
@property(nonatomic, strong) NSMutableDictionary *depthViews;
/* Serial of the last buffer use or GPU write. Staging textures also record
 * their writer here. Replaced buffers wait as spares for their last use. */
@property(nonatomic) uint64_t useSerial, writeSerial;
@property(nonatomic, strong) NSMutableDictionary *srvViews;
/* Texture-buffer views of a structured/raw SRV, keyed by byte offset, pixel
 * format and component type. Views share the MTLBuffer storage, so they are
 * dropped whenever a map-discard renames the buffer. */
@property(nonatomic, strong) NSMutableDictionary *bufferTextures;
/* The version (X2MetalVersion) the buffer currently uses; nil until the first
 * rename. */
@property(nonatomic, strong) X2MetalVersion *version;
/* Render-target views in a format other than the texture's (typeless
 * textures), by pixel format: one Metal view per format for the resource's
 * lifetime, so consecutive draws see the same attachment and share a pass. */
@property(nonatomic, strong) NSMutableDictionary<NSNumber *, id<MTLTexture>> *rtvViews;
@end
/* BC fallback totals (live resources), printed with the per-frame statistics. */
static _Atomic uint64_t g_bc_textures, g_bc_cpu_bytes, g_bc_gpu_bytes;
/* Live Metal memory by class, printed with the per-frame statistics so the
 * device total (currentAllocatedSize) can be split: render targets, depth
 * and UAV textures; sampled textures; constant buffers (with the D3D-visible
 * size, since they are backed by 64 KiB); other buffers; and the extra
 * versions map-discard creates for constant and for other buffers.  What is
 * left of the device total is transient staging, pipeline and internal
 * memory. */
enum { X2_MEM_TARGET, X2_MEM_TEXTURE, X2_MEM_CBUFFER, X2_MEM_BUFFER, X2_MEM_CB_VERSION, X2_MEM_VERSION, X2_MEM_KINDS };
static _Atomic uint64_t g_mem_bytes[X2_MEM_KINDS], g_mem_count[X2_MEM_KINDS], g_cb_d3d_bytes, g_cb_grown;
static void mem_add(int kind, int64_t bytes, int64_t count)
{
    atomic_fetch_add(&g_mem_bytes[kind], (uint64_t)bytes);
    atomic_fetch_add(&g_mem_count[kind], (uint64_t)count);
}
/* One memory of a buffer (see buffer_version in x2_gpu.h).  A version is out
 * (handed to the guest, not yet used), current, or a spare; a spare is reused
 * once no hold remains and the GPU finished its last use. */
enum { X2_VERSION_OUT, X2_VERSION_CURRENT, X2_VERSION_SPARE };
X2_DIRECT @interface X2MetalVersion : NSObject {
    @public X2MetalVersion *next;      /* spare list of the owner */
    @public uint64_t ownerId;          /* the owner's uid */
    @public uint8_t *bytes;            /* buffer.contents */
}
@property(nonatomic, strong) id<MTLBuffer> buffer;
@property(nonatomic, weak) X2MetalResource *owner;
@property(nonatomic) uint64_t serial;
@property(nonatomic) int holds, state;
/* Bytes counted under memKind by new_version (0 for the wrapper that
 * retire_current puts around a resource's original buffer). */
@property(nonatomic) int memKind;
@property(nonatomic) uint64_t memBytes;
@end
@implementation X2MetalVersion
- (void)dealloc { if (_memBytes) mem_add(_memKind, -(int64_t)_memBytes, -1); }
@end
@implementation X2MetalResource
- (void)dealloc
{
    while (spareHead) { X2MetalVersion *v=spareHead; spareHead=v->next; v->next=nil; }   /* not recursively */
    if (_bcFallback) atomic_fetch_sub(&g_bc_textures, 1);
    atomic_fetch_sub(&g_bc_cpu_bytes, _bcCpuBytes);
    atomic_fetch_sub(&g_bc_gpu_bytes, _bcGpuBytes);
    if (_memCounted) {
        mem_add(_memKind, -(int64_t)_memBytes, -1);
        if (_memKind == X2_MEM_CBUFFER) atomic_fetch_sub(&g_cb_d3d_bytes, _desc.width);
    }
}
@end
/* Shader binding metadata, parsed once when the shader loads. */
enum { X2_BIND_CBV=1, X2_BIND_SRV, X2_BIND_SAMPLER, X2_BIND_SRV_BUFFER, X2_BIND_UAV_TEXTURE, X2_BIND_UAV_BUFFER,
       X2_BIND_SRV_RAW };      /* structured or raw buffer read as device memory; size is its index in x2_sizes */
enum { X2_RAW_BUFFERS=16 };    /* most X2_BIND_SRV_RAW bindings of one shader */
/* Which encoder entry points bind_stage uses. */
enum { X2_STAGE_FRAGMENT=0, X2_STAGE_VERTEX=1, X2_STAGE_COMPUTE=2,
       /* The D3D stages inside one mesh function (tools/msl_mesh.py): their
        * slots start at g_mesh_base; the vertex stage's base is 0. */
       X2_STAGE_MESH_VS=3, X2_STAGE_MESH_HS=4, X2_STAGE_MESH_LAST=5, X2_STAGES };
enum { X2_SAMPLED_FLOAT=1, X2_SAMPLED_INT, X2_SAMPLED_UINT };
/* atomic: buffer slot of the device buffer that aliases a buffer UAV for its
 * atomics (UINT32_MAX when the shader has none). */
typedef struct { uint8_t kind, depth, sampled; uint32_t slot, metal, dimension, size, atomic; } x2_binding;
static const char *const k_sampled_names[]={"","float","int","uint"};
X2_DIRECT @interface X2MetalShader : NSObject {
    @public const x2_binding *table; NSUInteger bindingCount;      /* the bytes of bindings */
    /* Buffer slot of x2_sizes, the lengths of the raw buffers (rawCount of
     * them; 0: the shader has none).  tools/msl_raw_buffers.py */
    @public uint32_t sizesSlot, rawCount;
}
@property(nonatomic, strong) id<MTLLibrary> library;
@property(nonatomic, strong) id<MTLFunction> function;
@property(nonatomic, strong) id<MTLFunction> depth24Function;
/* Vertex entry that also writes the point size, for point lists; made on
 * first use (points_function). */
@property(nonatomic, strong) id<MTLFunction> pointsFunction;
@property(nonatomic, strong) id<MTLFunction> dualSourceFunction;
@property(nonatomic, strong) id<MTLFunction> dualSourceDepth24Function;
@property(nonatomic, strong) NSDictionary *interface;
@property(nonatomic, strong) NSString *key;
@property(nonatomic) uint64_t serial;
@property(nonatomic, strong) NSData *bindings;
@property(nonatomic, strong) id<MTLComputePipelineState> computePipeline;   /* compute shaders */
@property(nonatomic) MTLSize threadgroup;                                   /* compute shaders */
/* tools/shader_pack.py coverage_facts: the attribute a vertex shader passes
 * through as the position (-1: computed), and the components a pixel shader
 * that never discards writes to each target (0: unknown). */
@property(nonatomic) int positionAttribute;
@property(nonatomic) uint32_t targetMasks;     /* 4 bits per target */
/* The pack has MSL source for it, compiled at the first draw that uses the shader
 * (shader_ready): games create thousands of shaders they never draw with. */
@property(nonatomic) BOOL uncompiled;
@end
@implementation X2MetalShader
@end
X2_DIRECT @interface X2MetalLayout : NSObject
@property(nonatomic, strong) NSArray *elements;
@property(nonatomic) uint64_t serial;
@property(nonatomic) uint32_t slotMask;
@end
@implementation X2MetalLayout
@end
/* A clear waiting for the next render pass (on by default; X2_DEFER_CLEARS=0 encodes each clear as its own pass).  On a tile
 * GPU a clear pass stores the whole attachment and the following pass loads
 * it back; folding the clear into the next pass's load action removes both.
 * A pending clear is encoded as its own pass, exactly as before, before any
 * other encoder starts or the command buffer is committed, so every other
 * access keeps its order. */
X2_DIRECT @interface X2PendingClear : NSObject
@property(nonatomic, strong) X2MetalResource *resource;
@property(nonatomic, strong) id<MTLTexture> texture;
@property(nonatomic) NSUInteger level, slice;
@property(nonatomic) BOOL depth;             /* depth/stencil attachment instead of color */
@property(nonatomic) uint32_t flags;         /* depth: 1 = depth, 2 = stencil */
@property(nonatomic) MTLClearColor color;
@property(nonatomic) double depthValue;
@property(nonatomic) uint32_t stencil;
@end
@implementation X2PendingClear
@end
/* A cached pipeline with the vertex buffer slot mapping it was built for. */
X2_DIRECT @interface X2MetalPipeline : NSObject {
    @public int slots[32]; uint32_t classes[32], slotMask;     /* slotMask: the entries of slots that are used */
    @public id<MTLRenderPipelineState> _state;
    /* Mesh pipelines: where each vertex attribute of the function comes from
     * (format 0: not in the layout, reads zero). */
    @public struct { uint32_t format, slot, offset, instance, rate; } inputs[16];
    @public uint32_t zeroIndex;     /* vertex buffer index that needs the zero buffer (build_pipeline); 0: none */
}
@property(nonatomic, strong) id<MTLRenderPipelineState> state;
@end
@implementation X2MetalPipeline
@end
/* A mesh function for one combination of vertex and hull/domain or geometry
 * shaders (tools/msl_mesh.py). */
X2_DIRECT @interface X2MetalMesh : NSObject {
    @public uint32_t base[3][3], inputSlot, controlPoints, threads, attributeCount; uint8_t attributes[16];
    @public uint64_t serial;
}
@property(nonatomic, strong) id<MTLLibrary> library;
@property(nonatomic, strong) id<MTLFunction> function;
@property(nonatomic, strong) NSDictionary *interface;
@property(nonatomic, strong) NSString *key;
@end
@implementation X2MetalMesh
@end
/* Unique per shader/layout object, so a freed object's address cannot alias
 * a new one inside a pipeline key. */
static uint64_t g_object_serial;
X2_DIRECT @interface X2MetalSampler : NSObject { @public id<MTLSamplerState> _sampler; }
@property(nonatomic, strong) id<MTLSamplerState> sampler;
@end
@implementation X2MetalSampler
@end
X2_DIRECT @interface X2MetalQuery : NSObject
@property(nonatomic) uint32_t type;
@property(nonatomic) uint64_t samples, stamp, beginStamp;
@property(nonatomic) BOOL active, ready, disjoint;
/* Results resolve asynchronously: occlusion counts sum per-draw visibility
 * slots once the command holding End completes; timestamp and event queries
 * use the completion of the command buffer committed at End. */
@property(nonatomic, strong) NSMutableData *slots;
@property(nonatomic) uint64_t endSerial;
@property(nonatomic, strong) id<MTLCommandBuffer> command;
@property(nonatomic) NSInteger sample;   /* TIMESTAMP: slot in g_ts_buffer, -1 when not sampled */
@end
@implementation X2MetalQuery
@end

static int failed(const char *message)
{ snprintf(g_error, sizeof g_error, "%s", message); return 0; }
static const char *last_error(void) { return g_error; }
/* Commands are encoded in order into one open command buffer, as D3D11's
 * immediate context executes them, and committed only at Present or when the
 * CPU needs a result. Consecutive draws to the same attachments share one
 * render encoder. D3D11 device methods may run on loader threads, so every
 * entry point that encodes holds the recursive backend lock. */
static pthread_mutex_t g_lock;
static void unlock_backend(int *unused) { (void)unused; pthread_mutex_unlock(&g_lock); }
/* Waits for the lock held by another thread, reported every 600 frames. */
static uint64_t g_backend_contended_ns, g_backend_contended_n;
static void lock_backend(void)
{
    if (!pthread_mutex_trylock(&g_lock)) return;
    uint64_t t0 = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    pthread_mutex_lock(&g_lock);
    g_backend_contended_ns += clock_gettime_nsec_np(CLOCK_UPTIME_RAW) - t0;
    g_backend_contended_n++;
}
#define BACKEND_LOCK lock_backend(); int backend_lock_ __attribute__((cleanup(unlock_backend)))=0; (void)backend_lock_
static id<MTLCommandBuffer> g_cmd, g_last_cmd;
static id<MTLRenderCommandEncoder> g_render;
static id<MTLTexture> g_render_colors[8], g_render_depth;
static NSUInteger g_render_place[18];   /* level, slice of 8 colors, then depth */
/* What draw() last set on g_render.  D3D11 draws restate everything, but most
 * of it repeats the previous draw; every Metal set call costs a driver entry
 * and resource-list work, so only changes are sent.  Raw pointers suffice:
 * command buffers retain what an encoder references, so an address cannot be
 * reused by another object while g_render lives.  Reset with each encoder. */
enum { RC_BUFFERS=31, RC_TEXTURES=128, RC_SAMPLERS=16 };
typedef struct {
    BOOL valid;                     /* fixed-function fields below are set */
    const void *pipeline, *depth_state;
    uint32_t stencil_ref, winding, cull, fill, clip;
    float blend[4], bias[3];
    MTLViewport viewport;
    MTLScissorRect scissor;
    /* Indexed by rc_table: fragment, vertex, mesh. */
    const void *buffers[3][RC_BUFFERS]; NSUInteger offsets[3][RC_BUFFERS];
    const void *textures[3][RC_TEXTURES];
    const void *samplers[3][RC_SAMPLERS];
    uint32_t sizes[X2_STAGES][X2_RAW_BUFFERS];   /* what the slot marked with g_sizes_tag holds */
} x2_render_cache;
static x2_render_cache g_rc;
static inline int rc_table(int which) { return which>=X2_STAGE_MESH_VS?2:which; }
static uint32_t g_mesh_base[3][3];     /* of the mesh draw being encoded: stage, then buffer, texture, sampler */
static uint64_t g_rc_sets, g_rc_skips, g_rc_offsets;
static NSMutableArray *g_frames;
static uint64_t g_serial;
static _Atomic uint64_t g_completed;
static pthread_mutex_t g_completion_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t g_completion_changed = PTHREAD_COND_INITIALIZER;
static _Atomic unsigned g_completion_waiters;
static _Atomic uint64_t g_pending_buffers;
static _Atomic uint64_t g_gpu_execution_ns;
static uint64_t g_open_staging;
static x2_perf_gpu g_perf_gpu;
static BOOL g_readback_trace;
static uint64_t g_readback_frame;
static char g_async_error[512];
/* X2_GFX_TRACE: waits for the GPU, reported per 60 presents. */
static uint64_t g_submit_ns, g_submits, g_pipeline_builds;
static const x2_gpu_vertex_buffer *vertex_buffer(const x2_gpu_draw *d, uint32_t slot)
{
    static const x2_gpu_vertex_buffer unbound;
    return slot<d->vertex_count ? &d->vertex_buffers[slot] : &unbound;
}
/* Pipeline (PSO) compilation.  Render and compute pipelines are compiled from
 * the offline AIR when first needed; that last step to GPU code runs on the
 * draw thread.  A binary archive shipped as shaders/x2_pso.metallib (built
 * offline by metal-tt from harvested descriptors) supplies finished GPU code;
 * X2_PSO_HARVEST=1 records every pipeline created into an archive written to
 * Documents/x2_pso_harvest.metallib, the input for that offline step. */
static uint64_t g_pso_ns, g_pso_count, g_pso_harvested, g_pso_saved;
static id<MTLBinaryArchive> g_pso_archive, g_pso_harvest;
static void pso_init(void)
{
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        NSError *error=nil;
        NSURL *shipped=[[NSBundle mainBundle] URLForResource:@"x2_pso" withExtension:@"metallib" subdirectory:@"shaders"];
        if (shipped) {
            MTLBinaryArchiveDescriptor *d=[MTLBinaryArchiveDescriptor new]; d.url=shipped;
            g_pso_archive=[g_device newBinaryArchiveWithDescriptor:d error:&error];
            fprintf(stderr,"x2 Metal: PSO archive %s%s\n",g_pso_archive?"loaded":"rejected: ",
                    g_pso_archive?"":error.localizedDescription.UTF8String);
        }
        const char *h=getenv("X2_PSO_HARVEST");
        if (h && h[0]=='1') {
            g_pso_harvest=[g_device newBinaryArchiveWithDescriptor:[MTLBinaryArchiveDescriptor new] error:&error];
            fprintf(stderr,"x2 Metal: PSO harvest %s\n",g_pso_harvest?"on":error.localizedDescription.UTF8String);
        }
    });
}
static void pso_save(void)
{
    if (!g_pso_harvest || g_pso_harvested==g_pso_saved) return;
    NSError *error=nil;
    NSString *docs=NSSearchPathForDirectoriesInDomains(NSDocumentDirectory, NSUserDomainMask, YES).firstObject;
    NSURL *url=[NSURL fileURLWithPath:[docs stringByAppendingPathComponent:@"x2_pso_harvest.metallib"]];
    if ([g_pso_harvest serializeToURL:url error:&error]) g_pso_saved=g_pso_harvested;
    fprintf(stderr,"x2 Metal: PSO harvest saved %llu pipelines%s%s\n",(unsigned long long)g_pso_harvested,
            error?": ":"",error?error.localizedDescription.UTF8String:"");
}
/* X2_GFX_TRACE draw phases: checks, pipeline, view preparation, encoder, binding+draw. */
static uint64_t g_phase_ns[5], g_phase_mark, g_lock_wait_ns;
/* Per-draw phase timing, printed only with X2_GFX_TRACE=1: seven clock reads
 * a draw otherwise.  A clock read on arm64 includes an ISB, which drains the
 * pipeline, so in the middle of draw encoding it costs far more than its
 * ~10 ns in a tight loop (host sampling put ~4% of the render thread there). */
static int g_phase_on;
#define PHASE(i) do { if (g_phase_on) { uint64_t phase_now=now_ns(); g_phase_ns[i]+=phase_now-g_phase_mark; g_phase_mark=phase_now; } } while (0)
static uint64_t now_ns(void) { return clock_gettime_nsec_np(CLOCK_UPTIME_RAW); }
static id<MTLCommandBuffer> command(void)
{
    if (!g_cmd) {
        g_cmd=[g_queue commandBuffer]; if (!g_cmd) return nil;
        ++g_serial;
    }
    return g_cmd;
}
/* ---- Frame timeline (X2_FRAME_TRACE=<present>) ----
 * From that present on, 200 frames are recorded and then printed, one line
 * per frame, in ms since the first: when Present was entered, when it had a
 * drawable, when the drawable reached the screen; and per command buffer the
 * commit and the GPU's start and end.  Averages (gpu_ms, drawable_wait_ms)
 * cannot show which stage a late frame waited for; this does. */
enum { FT_FRAMES=200, FT_BUFFERS=1200 };
static struct { uint64_t enter, got; _Atomic uint64_t shown; } g_ft[FT_FRAMES];
static struct { uint32_t frame; uint64_t commit; _Atomic uint64_t start, end; } g_ft_cmd[FT_BUFFERS];
static _Atomic unsigned g_ft_ncmd; static uint64_t g_ft_present;
static int ft_frame(void)            /* the frame being recorded, or -1 */
{
    static int64_t first=-1;
    if (first<0) { const char *e=getenv("X2_FRAME_TRACE"); first=e?atoll(e):0; }
    if (!first || g_ft_present<(uint64_t)first || g_ft_present>=(uint64_t)first+FT_FRAMES) return -1;
    return (int)(g_ft_present-(uint64_t)first);
}
static void ft_commit(id<MTLCommandBuffer> cmd, int f)
{
    if (f<0) return;
    unsigned k=atomic_fetch_add(&g_ft_ncmd,1);
    if (k>=FT_BUFFERS) return;
    g_ft_cmd[k].frame=(uint32_t)f; g_ft_cmd[k].commit=now_ns();
    [cmd addCompletedHandler:^(id<MTLCommandBuffer> done) {
        atomic_store(&g_ft_cmd[k].start,(uint64_t)(done.GPUStartTime*1e9));
        atomic_store(&g_ft_cmd[k].end,(uint64_t)(done.GPUEndTime*1e9));
    }];
}
static void ft_next(void)            /* a present finished */
{
    static BOOL printed;
    BOOL recording=ft_frame()>=0;
    g_ft_present++;
    const char *e=getenv("X2_FRAME_TRACE");
    if (printed || recording || !e || !g_ft[0].enter || g_ft_present<(uint64_t)atoll(e)+FT_FRAMES+30) return;
    printed=YES;
    uint64_t zero=g_ft[0].enter;
#define FT_MS(t) ((t)?((double)(int64_t)((t)-zero))/1e6:-1.0)
    for (unsigned i=0;i<FT_FRAMES;i++) {
        fprintf(stderr,"x2 frame: %u enter %.2f got %.2f shown %.2f",i,FT_MS(g_ft[i].enter),FT_MS(g_ft[i].got),FT_MS(atomic_load(&g_ft[i].shown)));
        for (unsigned k=0;k<FT_BUFFERS && k<atomic_load(&g_ft_ncmd);k++) if (g_ft_cmd[k].frame==i)
            fprintf(stderr," | %.2f %.2f %.2f",FT_MS(g_ft_cmd[k].commit),FT_MS(atomic_load(&g_ft_cmd[k].start)),FT_MS(atomic_load(&g_ft_cmd[k].end)));
        fputc(10,stderr);
    }
#undef FT_MS
}
/* Why render passes end: a count per source line that closed an open pass
 * (x4, plus a sub-reason at the draw site), printed every 600 frames.  On a
 * tile GPU every pass break stores and reloads its attachments. */
#define X2_BREAK_LINES 4096
static uint32_t g_break_count[X2_BREAK_LINES*4];
static unsigned g_break_sub;
#define end_render() end_render_at(__LINE__)
/* Attachment traffic (bytes, summed over passes and printed every 600
 * frames): what Load/Store actions move between memory and tile memory, and
 * the part of it spent on attachments no draw in the pass touched (depth or
 * stencil with both tests off, colors no draw wrote). */
static uint64_t g_att_load, g_att_store, g_att_idle_depth, g_att_idle_color, g_att_idle_depth_n, g_att_idle_color_n;
static uint64_t g_pass_depth_bytes, g_pass_color_bytes[8];
static BOOL g_pass_depth_used; static unsigned g_pass_colors_written;
static unsigned format_bytes(MTLPixelFormat f)
{
    switch (f) {
    case MTLPixelFormatR8Unorm: case MTLPixelFormatR8Snorm: case MTLPixelFormatR8Uint: case MTLPixelFormatR8Sint: case MTLPixelFormatA8Unorm: return 1;
    case MTLPixelFormatR16Float: case MTLPixelFormatR16Unorm: case MTLPixelFormatR16Uint: case MTLPixelFormatRG8Unorm: case MTLPixelFormatDepth16Unorm: return 2;
    case MTLPixelFormatRGBA16Float: case MTLPixelFormatRGBA16Unorm: case MTLPixelFormatRGBA16Uint: case MTLPixelFormatRG32Float: case MTLPixelFormatRG32Uint: return 8;
    case MTLPixelFormatRGBA32Float: case MTLPixelFormatRGBA32Uint: return 16;
    case MTLPixelFormatDepth32Float_Stencil8: return 5;
    default: return 4;
    }
}
/* Store liveness (X2_ATT_LIVENESS=1, measurement only): every stored
 * attachment subresource stays pending until something reads its texture (a
 * later pass loading it, a shader binding of any view of it, a copy or mip
 * generation from it), or until a clear or a pass that does not load it
 * replaces it unread: those bytes were stored for nothing.  Reads are counted
 * per texture, not per subresource, so the unread figure is a lower bound.
 * Also counted: depth stored by a pass that never wrote depth or stencil. */
typedef struct { const void *root; NSUInteger level, slice; uint64_t bytes; uint32_t w, h, fmt; } x2_live_store;
static x2_live_store g_live[1024]; static unsigned g_live_n;
static uint64_t g_live_read, g_live_dead, g_live_depth_unwritten;
static BOOL g_pass_depth_written;
typedef struct { uint32_t w, h, fmt; uint64_t bytes; } x2_live_group;
static x2_live_group g_live_groups[32];
static BOOL has_stencil(id<MTLTexture> texture);
static BOOL att_liveness(void)
{
    static int on=-1;
    if (on<0) { const char *e=getenv("X2_ATT_LIVENESS"); on=e && e[0]=='1'; }
    return on;
}
static const void *texture_root(id<MTLTexture> t)
{
    while (t.parentTexture) t=t.parentTexture;
    return (__bridge const void *)t;
}
static void live_read(id<MTLTexture> t)
{
    if (!g_live_n || !t || !att_liveness()) return;
    const void *root=texture_root(t);
    for (unsigned i=0;i<g_live_n;)
        if (g_live[i].root==root) { g_live_read+=g_live[i].bytes; g_live[i]=g_live[--g_live_n]; } else i++;
}
static void live_kill(id<MTLTexture> t, NSUInteger level, NSUInteger slice)
{
    if (!g_live_n || !t || !att_liveness()) return;
    const void *root=texture_root(t);
    for (unsigned i=0;i<g_live_n;i++) {
        if (g_live[i].root!=root || g_live[i].level!=level || g_live[i].slice!=slice) continue;
        x2_live_store s=g_live[i]; g_live[i]=g_live[--g_live_n];
        g_live_dead+=s.bytes;
        unsigned g=0;
        while (g<32 && g_live_groups[g].bytes && !(g_live_groups[g].w==s.w && g_live_groups[g].h==s.h && g_live_groups[g].fmt==s.fmt)) g++;
        if (g<32) { g_live_groups[g].w=s.w; g_live_groups[g].h=s.h; g_live_groups[g].fmt=s.fmt; g_live_groups[g].bytes+=s.bytes; }
        return;
    }
}
static void live_store(id<MTLTexture> t, NSUInteger level, NSUInteger slice, uint64_t bytes)
{
    if (!t || !att_liveness()) return;
    const void *root=texture_root(t);
    for (unsigned i=0;i<g_live_n;i++)
        if (g_live[i].root==root && g_live[i].level==level && g_live[i].slice==slice) { g_live[i].bytes=bytes; return; }
    if (g_live_n<1024)
        g_live[g_live_n++]=(x2_live_store){root,level,slice,bytes,(uint32_t)(t.width>>level),(uint32_t)(t.height>>level),(uint32_t)t.pixelFormat};
}
static void end_pass_traffic(void)
{
    if (g_pass_depth_bytes && !g_pass_depth_written) g_live_depth_unwritten+=g_pass_depth_bytes;
    g_pass_depth_written=NO;
    if (g_pass_depth_bytes && !g_pass_depth_used) { g_att_idle_depth+=g_pass_depth_bytes; g_att_idle_depth_n++; }
    BOOL idle=NO;
    for (unsigned i=0;i<8;i++) if (g_pass_color_bytes[i] && !(g_pass_colors_written>>i&1)) { g_att_idle_color+=g_pass_color_bytes[i]; idle=YES; }
    g_att_idle_color_n+=idle;
    g_pass_depth_bytes=0; memset(g_pass_color_bytes,0,sizeof g_pass_color_bytes); g_pass_depth_used=NO; g_pass_colors_written=0;
}
static void end_render_at(unsigned line)
{
    if (!g_render) return;
    end_pass_traffic();
    if (line<X2_BREAK_LINES) g_break_count[line*4+(g_break_sub&3)]++;
    g_break_sub=0;
    [g_render endEncoding]; g_render=nil; g_render_depth=nil; g_render_counting=NO; g_rc.valid=NO;
    for (unsigned i=0;i<8;i++) g_render_colors[i]=nil;
}
static NSMutableArray<X2PendingClear *> *g_pending_clears;
static uint64_t g_render_passes, g_clear_passes, g_clears_merged;

/* ---- Passes that replace a whole color target ----
 * D3D11 has no load action, so every pass loads what its targets held.  A
 * full-screen draw that overwrites every pixel makes that load useless, and
 * on a tile GPU it is a copy of the whole image from memory.  Most passes of
 * a deferred renderer's lighting and post-processing are one such draw.
 *
 * covers_target proves the overwrite for the first draw of a pass from facts
 * only: the position is a vertex attribute (positionAttribute), and its
 * vertices, read from the buffer, span the target in one rectangle or one
 * triangle; nothing can reject a fragment (viewport and scissor are the
 * whole target, no depth or stencil test, no clip against near/far, not
 * facing away, no discard, no coverage output).  replaces_target adds, per
 * target, that no blending happens and all components are written.
 * X2_LOAD_ELIDE=0 loads always. */
static uint64_t g_loads_elided, g_load_elided_bytes;
static BOOL face_drawn(const x2_gpu_raster_desc *raster, const float *a, const float *b, const float *c)
{
    float area=(b[0]-a[0])*(c[1]-a[1])-(b[1]-a[1])*(c[0]-a[0]);     /* > 0: counterclockwise on screen */
    if (area==0) return NO;
    BOOL front=(area>0)==(raster->front_ccw!=0);
    return raster->cull==1 || front==(raster->cull==3);             /* cull 2 = front faces, 3 = back faces */
}
static BOOL covers_target(const x2_gpu_draw *d, X2MetalShader *vs, X2MetalLayout *layout, NSUInteger width, NSUInteger height)
{
    static int on=-1;
    if (on<0) { const char *e=getenv("X2_LOAD_ELIDE"); on=!(e && e[0]=='0'); }
    if (!on || vs.positionAttribute<0 || d->indirect || !d->instances) return NO;
    const x2_gpu_raster_desc *raster=&d->raster;
    if (raster->fill!=3 || d->blend.alpha_to_coverage) return NO;
    if (raster->scissor && (d->scissor.left>0 || d->scissor.top>0 || d->scissor.right<(int64_t)width || d->scissor.bottom<(int64_t)height)) return NO;
    if (d->viewport.x!=0 || d->viewport.y!=0 || d->viewport.width!=width || d->viewport.height!=height) return NO;
    if (d->depth && ((d->depth_state.enable && d->depth_state.comparison!=8) || d->depth_state.stencil_enable)) return NO;
    BOOL strip=d->topology==5 && d->count==4, list=d->topology==4 && (d->count==3 || d->count==6), one=d->topology==5 && d->count==3;
    if (!strip && !list && !one) return NO;
    NSDictionary *element=nil;
    for (NSDictionary *e in layout.elements) if ([e[@"attribute"] intValue]==vs.positionAttribute) element=e;
    if (!element || [element[@"class"] unsignedIntValue]) return NO;
    uint32_t format=[element[@"format"] unsignedIntValue], slot=[element[@"slot"] unsignedIntValue];
    unsigned n=format==2?4:format==6?3:format==16?2:0;      /* R32G32B32A32/R32G32B32/R32G32_FLOAT */
    if (!n || slot>=32) return NO;
    X2MetalResource *vb=(__bridge X2MetalResource *)vertex_buffer(d,slot)->resource;
    if (!vb.buffer || vb.writeSerial || vb.buffer.storageMode!=MTLStorageModeShared) return NO;
    X2MetalResource *ib=d->indexed?(__bridge X2MetalResource *)d->index_buffer:nil;
    unsigned wide=d->index_format==57?2:4;
    if (d->indexed && (!ib.buffer || ib.writeSerial || ib.buffer.storageMode!=MTLStorageModeShared ||
                       d->index_offset+((uint64_t)d->start+d->count)*wide>ib.buffer.length)) return NO;
    float p[6][4];
    for (uint32_t i=0;i<d->count;i++) {
        int64_t v=(int64_t)d->start+i;
        if (d->indexed) {
            const uint8_t *q=(const uint8_t *)ib.buffer.contents+d->index_offset+((uint64_t)d->start+i)*wide;
            v=(wide==2?*(const uint16_t *)q:*(const uint32_t *)q)+(int64_t)d->base_vertex;
        }
        uint64_t at=vertex_buffer(d,slot)->offset+(uint64_t)v*vertex_buffer(d,slot)->stride+[element[@"offset"] unsignedIntValue];
        if (v<0 || at+4*n>vb.buffer.length) return NO;
        p[i][2]=0; p[i][3]=1;
        memcpy(p[i],(const uint8_t *)vb.buffer.contents+at,4*n);
        if (p[i][3]!=1 || !(p[i][2]>=0 && p[i][2]<=1)) return NO;
    }
    if (d->count==3) {
        /* One triangle: every corner of the target on the inner side of each edge. */
        float area=(p[1][0]-p[0][0])*(p[2][1]-p[0][1])-(p[1][1]-p[0][1])*(p[2][0]-p[0][0]);
        if (area==0 || !face_drawn(raster,p[0],p[1],p[2])) return NO;
        for (int c=0;c<4;c++) for (int e=0;e<3;e++) {
            const float *a=p[e], *b=p[(e+1)%3]; float x=c&1?1:-1, y=c&2?1:-1;
            float side=(b[0]-a[0])*(y-a[1])-(b[1]-a[1])*(x-a[0]);
            if (area>0 ? side<0 : side>0) return NO;
        }
        return YES;
    }
    /* Two triangles: an axis-aligned rectangle's corners, the two triangles
     * sharing its diagonal, reaching past the target on every side. */
    float x0=p[0][0], x1=x0, y0=p[0][1], y1=y0;
    for (uint32_t i=1;i<d->count;i++) { x0=MIN(x0,p[i][0]); x1=MAX(x1,p[i][0]); y0=MIN(y0,p[i][1]); y1=MAX(y1,p[i][1]); }
    if (!(x0<=-1 && x1>=1 && y0<=-1 && y1>=1)) return NO;
    if (!face_drawn(raster,p[0],p[1],p[2])) return NO;
    if (strip ? !face_drawn(raster,p[2],p[1],p[3]) : !face_drawn(raster,p[3],p[4],p[5])) return NO;
    unsigned corner[6];
    for (uint32_t i=0;i<d->count;i++) {
        if ((p[i][0]!=x0 && p[i][0]!=x1) || (p[i][1]!=y0 && p[i][1]!=y1)) return NO;
        corner[i]=(p[i][0]==x1)|(p[i][1]==y1)<<1;
    }
    unsigned a=1u<<corner[0]|1u<<corner[1]|1u<<corner[2];
    unsigned b=strip?1u<<corner[1]|1u<<corner[2]|1u<<corner[3]:1u<<corner[3]|1u<<corner[4]|1u<<corner[5];
    /* Three distinct corners each; together all four; the shared pair is a diagonal. */
    return __builtin_popcount(a)==3 && __builtin_popcount(b)==3 && (a|b)==15 && ((a&b)==9 || (a&b)==6);
}
static BOOL replaces_target(X2MetalShader *ps, uint32_t i, const x2_gpu_blend_target *blend, MTLPixelFormat format)
{
    unsigned need;
    switch (format) {
    case MTLPixelFormatR8Unorm: case MTLPixelFormatR16Float: case MTLPixelFormatR32Float: case MTLPixelFormatR16Unorm: need=1; break;
    case MTLPixelFormatRG8Unorm: case MTLPixelFormatRG16Float: case MTLPixelFormatRG16Unorm: case MTLPixelFormatRG32Float: need=3; break;
    case MTLPixelFormatRG11B10Float: case MTLPixelFormatRGB9E5Float: need=7; break;
    default: need=15;
    }
    return ps && !blend->enable && (blend->write_mask&need)==need && (ps.targetMasks>>(4*i)&need)==need;
}
/* Draws encoded since the last commit.  X2_COMMIT_DRAWS=<n> commits the open
 * command buffer at the first pass boundary after n draws, so the GPU starts
 * on the frame while the CPU still encodes the rest (otherwise most of a
 * frame waits for the commit at Present).  0 or unset: off. */
static uint64_t g_draws_since_commit;
static uint64_t commit_draws(void)
{
    static long long n=-1;
    if (n<0) { const char *e=getenv("X2_COMMIT_DRAWS"); n=e?strtoll(e,NULL,10):0; if (n<0) n=0; }
    return (uint64_t)n;
}
static BOOL defer_clears(void)
{
    static int on=-1;
    if (on<0) { const char *e=getenv("X2_DEFER_CLEARS"); on=!(e && e[0]=='0'); }
    return on;
}
/* X2_HOLD_CLEARS=0: every encoder encodes all pending clears first. */
static BOOL hold_clears(void)
{
    static int on=-1;
    if (on<0) { const char *e=getenv("X2_HOLD_CLEARS"); on=!(e && e[0]=='0'); }
    return on;
}
static void clear_attachment(MTLRenderPassDescriptor *pass, X2PendingClear *c)
{
    if (!c.depth) {
        MTLRenderPassColorAttachmentDescriptor *a=pass.colorAttachments[0];
        a.texture=c.texture; a.level=c.level; a.slice=c.slice;
        a.loadAction=MTLLoadActionClear; a.storeAction=MTLStoreActionStore; a.clearColor=c.color;
        return;
    }
    pass.depthAttachment.texture=c.texture; pass.depthAttachment.level=c.level; pass.depthAttachment.slice=c.slice;
    pass.depthAttachment.loadAction=(c.flags&1)?MTLLoadActionClear:MTLLoadActionLoad;
    pass.depthAttachment.storeAction=MTLStoreActionStore; pass.depthAttachment.clearDepth=c.depthValue;
    if (c.texture.pixelFormat==MTLPixelFormatDepth32Float_Stencil8) {
        pass.stencilAttachment.texture=c.texture; pass.stencilAttachment.level=c.level; pass.stencilAttachment.slice=c.slice;
        pass.stencilAttachment.loadAction=(c.flags&2)?MTLLoadActionClear:MTLLoadActionLoad;
        pass.stencilAttachment.storeAction=MTLStoreActionStore; pass.stencilAttachment.clearStencil=c.stencil;
    }
}
static id<MTLCommandBuffer> command(void);
/* ---- GPU time per pass (X2_GPU_PASS_PROFILE=1) ----
 * Every 240 frames one whole frame is sampled: each render and compute pass
 * gets GPU timestamps at its start and end (stage-boundary counters).  Passes
 * are grouped by what they draw into (size, formats) and the first shader,
 * averaged over the sampled frames, and the most expensive groups are printed
 * every 5 samples.  Xcode's frame capture needs a Mac; this needs nothing.
 * X2_GPU_PASS_SEQUENCE=1 also lists every pass of each fifth sampled frame in
 * order, with its attachments (short texture id, mip/slice, L loaded or C
 * cleared): which targets a run of short passes alternates between. */
static BOOL pending(uint64_t serial);
enum { PP_MAX=1024 };
/* Shaders drawn in a pass: pixel and vertex shader key prefixes, draws and
 * primitives (vertices or indices / 3 for triangle lists, times instances). */
enum { PP_SHADERS=24 };
typedef struct { char name[24]; uint64_t draws, prims; } pp_shader;
typedef struct { uint64_t sig; uint32_t draws, nshaders; pp_shader shaders[PP_SHADERS]; char label[136], targets[200]; } pp_pass;
typedef struct { uint64_t sig; double ticks; uint64_t passes, draws; uint32_t nshaders; pp_shader shaders[PP_SHADERS]; char label[136]; } pp_group;
static id<MTLCounterSampleBuffer> g_pp_buffer;
static pp_pass g_pp[PP_MAX];
static uint32_t g_pp_n, g_pp_cur=UINT32_MAX;
static BOOL g_pp_capturing, g_pp_pending;
static uint64_t g_pp_pending_serial, g_pp_frames, g_pp_presents;
static pp_group g_pp_groups[512];
static uint32_t g_pp_ngroups;
static MTLTimestamp g_pp_cpu0, g_pp_gpu0;
static double g_pp_span_ticks, g_pp_idle_ticks;
static double g_pp_ns=1;   /* ns per GPU tick, known after the first report */
static BOOL pp_sequence(void)
{
    static int on=-1;
    if (on<0) { const char *e=getenv("X2_GPU_PASS_SEQUENCE"); on=e && e[0]=='1'; }
    return on;
}
static void pp_init(void)
{
    const char *e=getenv("X2_GPU_PASS_PROFILE");
    if (!e || e[0]!='1') return;
    if (![g_device supportsCounterSampling:MTLCounterSamplingPointAtStageBoundary]) {
        fprintf(stderr,"x2 Metal: pass profile unavailable (no stage-boundary counter sampling)\n"); return;
    }
    id<MTLCounterSet> set=nil;
    for (id<MTLCounterSet> cs in g_device.counterSets) if ([cs.name isEqualToString:MTLCommonCounterSetTimestamp]) set=cs;
    if (!set) { fprintf(stderr,"x2 Metal: pass profile unavailable (no timestamp counter set)\n"); return; }
    MTLCounterSampleBufferDescriptor *d=[MTLCounterSampleBufferDescriptor new];
    d.counterSet=set; d.storageMode=MTLStorageModeShared; d.sampleCount=2*PP_MAX;
    NSError *err=nil;
    g_pp_buffer=[g_device newCounterSampleBufferWithDescriptor:d error:&err];
    if (!g_pp_buffer) { fprintf(stderr,"x2 Metal: pass profile: %s\n",err.localizedDescription.UTF8String); return; }
    [g_device sampleTimestamps:&g_pp_cpu0 gpuTimestamp:&g_pp_gpu0];
    fprintf(stderr,"x2 Metal: pass profile on (one frame in 240)\n");
}
/* A new pass in the sampled frame: returns its sample index pair base, or -1. */
static long pp_begin(const char *label, uint64_t sig)
{
    if (!g_pp_capturing || g_pp_n>=PP_MAX) { g_pp_cur=UINT32_MAX; return -1; }
    pp_pass *p=&g_pp[g_pp_n];
    p->sig=sig; p->draws=0; p->nshaders=0; p->targets[0]=0;
    snprintf(p->label,sizeof p->label,"%s",label);
    g_pp_cur=g_pp_n;
    return 2*(long)g_pp_n++;
}
static void pp_add_shader(pp_shader *list, uint32_t *n, const char *name, uint64_t draws, uint64_t prims)
{
    uint32_t i=0;
    while (i<*n && strcmp(list[i].name,name)) i++;
    if (i==*n) {
        if (*n==PP_SHADERS) i=PP_SHADERS-1;   /* the last slot collects the rest */
        else { snprintf(list[i].name,sizeof list[i].name,"%s",name); list[i].draws=list[i].prims=0; (*n)++; }
    }
    list[i].draws+=draws; list[i].prims+=prims;
}
static int pp_by_draws(const void *a, const void *b)
{
    const pp_shader *x=a, *y=b;
    return (x->prims<y->prims)-(x->prims>y->prims);
}
static void pp_render(MTLRenderPassDescriptor *pass, const char *label, uint64_t sig)
{
    long k=pp_begin(label,sig);
    if (k<0) return;
    MTLRenderPassSampleBufferAttachmentDescriptor *a=pass.sampleBufferAttachments[0];
    a.sampleBuffer=g_pp_buffer;
    a.startOfVertexSampleIndex=(NSUInteger)k; a.endOfVertexSampleIndex=MTLCounterDontSample;
    a.startOfFragmentSampleIndex=MTLCounterDontSample; a.endOfFragmentSampleIndex=(NSUInteger)k+1;
}
static id<MTLComputeCommandEncoder> pp_compute(id<MTLCommandBuffer> cmd, const char *label, uint64_t sig)
{
    long k=pp_begin(label,sig);
    if (k<0) return [cmd computeCommandEncoder];
    MTLComputePassDescriptor *d=[MTLComputePassDescriptor computePassDescriptor];
    MTLComputePassSampleBufferAttachmentDescriptor *a=d.sampleBufferAttachments[0];
    a.sampleBuffer=g_pp_buffer; a.startOfEncoderSampleIndex=(NSUInteger)k; a.endOfEncoderSampleIndex=(NSUInteger)k+1;
    return [cmd computeCommandEncoderWithDescriptor:d];
}
static int pp_by_ticks(const void *a, const void *b)
{
    const pp_group *x=a, *y=b;
    return x->ticks<y->ticks ? 1 : x->ticks>y->ticks ? -1 : 0;
}
/* Called by present: resolve a finished sample, start the next one. */
static void pp_frame(void)
{
    if (!g_pp_buffer) return;
    if (g_pp_capturing) {               /* the sampled frame ends at this present */
        g_pp_capturing=NO; g_pp_pending=YES; g_pp_pending_serial=g_serial;
        return;
    }
    if (g_pp_pending && !pending(g_pp_pending_serial)) {
        g_pp_pending=NO;
        NSData *data=g_pp_n?[g_pp_buffer resolveCounterRange:NSMakeRange(0,2*g_pp_n)]:nil;
        const MTLCounterResultTimestamp *ts=data.bytes;
        /* Per pass, in encoding (= completion) order: busy = end - max(start,
         * previous end); a start after the previous end is an idle bubble
         * (the GPU waited for the CPU to commit).  A tile GPU overlaps
         * passes, so start-to-end alone is mostly waiting.  Start samples
         * not written in this frame keep stale values from an earlier one
         * and are recognized by lying far before the frame. */
        uint64_t lo=UINT64_MAX;
        for (uint32_t k=0;ts && k<g_pp_n && 2*k+1<data.length/sizeof *ts;k++) {
            uint64_t b=ts[2*k+1].timestamp;
            if (b!=MTLCounterErrorValue && b && b<lo) lo=b;
        }
        uint64_t first=0, last=0, prev=0;
        for (uint32_t k=0;ts && lo!=UINT64_MAX && k<g_pp_n && 2*k+1<data.length/sizeof *ts;k++) {
            uint64_t a=ts[2*k].timestamp, b=ts[2*k+1].timestamp;
            if (b==MTLCounterErrorValue || b==0) continue;
            BOOL fresh=a!=MTLCounterErrorValue && a && a<=b && a+200000000ull>=lo;
            uint64_t from=prev;
            if (fresh && (!prev || a>prev)) {
                if (prev) g_pp_idle_ticks+=(double)(a-prev);
                from=a;
            }
            if (!from || b<from) { if (b>prev) prev=b; if (!first) first=b; continue; }
            uint64_t dt=b-from;
            if (pp_sequence() && g_pp_frames%5==4) {
                uint64_t prims=0;
                for (uint32_t i=0;i<g_pp[k].nshaders;i++) prims+=g_pp[k].shaders[i].prims;
                fprintf(stderr,"x2 Metal: seq %3u %6.3f ms draws %3u kprims %6.1f %s |%s\n",k,(double)dt*g_pp_ns/1e6,g_pp[k].draws,
                        prims/1e3,g_pp[k].label,g_pp[k].targets);
            }
            if (!first) first=from;
            prev=b; last=b;
            uint32_t g=0;
            while (g<g_pp_ngroups && g_pp_groups[g].sig!=g_pp[k].sig) g++;
            if (g==g_pp_ngroups) {
                if (g_pp_ngroups==512) continue;
                memset(&g_pp_groups[g],0,sizeof g_pp_groups[g]);
                g_pp_groups[g].sig=g_pp[k].sig;
                memcpy(g_pp_groups[g].label,g_pp[k].label,sizeof g_pp_groups[g].label);
                g_pp_ngroups++;
            }
            g_pp_groups[g].ticks+=(double)dt; g_pp_groups[g].passes++; g_pp_groups[g].draws+=g_pp[k].draws;
            for (uint32_t i=0;i<g_pp[k].nshaders;i++)
                pp_add_shader(g_pp_groups[g].shaders,&g_pp_groups[g].nshaders,g_pp[k].shaders[i].name,
                              g_pp[k].shaders[i].draws,g_pp[k].shaders[i].prims);
        }
        if (last>first) g_pp_span_ticks+=(double)(last-first);
        g_pp_frames++;
        if (g_pp_frames%5==0) {
            /* GPU ticks to ns against the CPU timestamp (nanoseconds). */
            MTLTimestamp cpu1, gpu1; [g_device sampleTimestamps:&cpu1 gpuTimestamp:&gpu1];
            double ns_per_tick=gpu1>g_pp_gpu0 ? (double)(cpu1-g_pp_cpu0)/(double)(gpu1-g_pp_gpu0) : 1.0;
            g_pp_ns=ns_per_tick;
            double total=0;
            for (uint32_t g=0;g<g_pp_ngroups;g++) total+=g_pp_groups[g].ticks;
            qsort(g_pp_groups,g_pp_ngroups,sizeof *g_pp_groups,pp_by_ticks);
            fprintf(stderr,"x2 Metal: pass profile over %llu frames: busy %.2f ms/frame, idle bubbles %.2f ms, first-to-last %.2f ms (%.3f ns/tick)\n",
                    (unsigned long long)g_pp_frames,total*ns_per_tick/1e6/g_pp_frames,g_pp_idle_ticks*ns_per_tick/1e6/g_pp_frames,
                    g_pp_span_ticks*ns_per_tick/1e6/g_pp_frames,ns_per_tick);
            for (uint32_t g=0;g<g_pp_ngroups && g<25;g++)
                fprintf(stderr,"  %6.2f ms %5.1f%%  passes %.1f draws %.1f  %s\n",
                        g_pp_groups[g].ticks*ns_per_tick/1e6/g_pp_frames,100.0*g_pp_groups[g].ticks/(total>0?total:1),
                        (double)g_pp_groups[g].passes/g_pp_frames,(double)g_pp_groups[g].draws/g_pp_frames,g_pp_groups[g].label);
            for (uint32_t g=0;g<g_pp_ngroups && g<3;g++) {
                pp_group *G=&g_pp_groups[g];
                qsort(G->shaders,G->nshaders,sizeof *G->shaders,pp_by_draws);
                fprintf(stderr,"x2 Metal: pass group %u shaders (ps/vs, draws, kprims per frame):",g+1);
                for (uint32_t i=0;i<G->nshaders && i<16;i++)
                    fprintf(stderr," %s %.1f %.1f;",G->shaders[i].name,(double)G->shaders[i].draws/g_pp_frames,
                            G->shaders[i].prims/1e3/g_pp_frames);
                fputc(10,stderr);
            }
            g_pp_ngroups=0; g_pp_frames=0; g_pp_span_ticks=0; g_pp_idle_ticks=0;
        }
    }
    if (!g_pp_pending && ++g_pp_presents%240==0) { g_pp_capturing=YES; g_pp_n=0; }
}

/* Encode one clear as its own pass (the behaviour without deferral). */
static int encode_clear(X2PendingClear *c)
{
    MTLRenderPassDescriptor *pass=[MTLRenderPassDescriptor renderPassDescriptor];
    clear_attachment(pass,c);
    if (!c.depth || c.flags==3 || !has_stencil(c.texture)) live_kill(c.texture,c.level,c.slice);
    else live_read(c.texture);   /* the other aspect is loaded */
    if (g_pp_capturing) {
        char label[136];
        snprintf(label,sizeof label,"clear %lux%lu fmt %lu",(unsigned long)c.texture.width,(unsigned long)c.texture.height,
                 (unsigned long)c.texture.pixelFormat);
        pp_render(pass,label,0xC1EA000000000000ull^((uint64_t)c.texture.width<<32)^((uint64_t)c.texture.height<<16)^c.texture.pixelFormat);
    }
    end_render();
    id<MTLRenderCommandEncoder> encoder=[command() renderCommandEncoderWithDescriptor:pass];
    if (!encoder) return failed("could not allocate Metal clear encoder");
    [encoder endEncoding];
    g_clear_passes++;
    return 1;
}
/* A pending clear waits until its resource is used: a render pass on it takes
 * the clear over (take_clears), and whatever else reads or writes it encodes
 * the clear first (settle).  Work on other resources leaves it pending. */
static int flush_clears(void)
{
    if (!g_pending_clears.count) return 1;
    NSArray<X2PendingClear *> *all=g_pending_clears;
    g_pending_clears=nil;
    int ok=1;
    for (X2PendingClear *c in all) { c.resource->clears--; ok&=encode_clear(c); }
    return ok;
}
static int settle(__unsafe_unretained X2MetalResource *r)
{
    if (!r || !r->clears) return 1;
    if (!hold_clears()) return flush_clears();
    int ok=1;
    for (NSUInteger i=0;r->clears && i<g_pending_clears.count;) {
        X2PendingClear *c=g_pending_clears[i];
        if (c.resource!=r) { i++; continue; }
        [g_pending_clears removeObjectAtIndex:i];
        r->clears--; ok&=encode_clear(c);
    }
    return ok;
}
static int clear_now_or_later(X2PendingClear *c)
{
    end_render();
    if (!defer_clears()) return encode_clear(c);
    if (!g_pending_clears) g_pending_clears=[NSMutableArray array];
    for (NSUInteger i=0;i<g_pending_clears.count;i++) {
        X2PendingClear *old=g_pending_clears[i];
        if (old.texture!=c.texture || old.level!=c.level || old.slice!=c.slice || old.depth!=c.depth) continue;
        if (c.depth) {   /* keep the aspect the new clear does not cover */
            if (!(c.flags&1) && (old.flags&1)) { c.flags|=1; c.depthValue=old.depthValue; }
            if (!(c.flags&2) && (old.flags&2)) { c.flags|=2; c.stencil=old.stencil; }
        }
        [g_pending_clears removeObjectAtIndex:i]; old.resource->clears--;
        break;
    }
    [g_pending_clears addObject:c]; c.resource->clears++;
    return 1;
}
/* A render pass about to start on these attachments takes over their pending clears. */
static void take_clears(MTLRenderPassDescriptor *pass, uint32_t ncolor)
{
    if (!g_pending_clears.count) return;
    NSMutableArray<X2PendingClear *> *rest=[NSMutableArray array];
    for (X2PendingClear *c in g_pending_clears) {
        BOOL taken=NO;
        if (!c.depth) {
            for (uint32_t i=0;i<ncolor && !taken;i++) {
                MTLRenderPassColorAttachmentDescriptor *a=pass.colorAttachments[i];
                if (a.texture==c.texture && a.level==c.level && a.slice==c.slice) {
                    a.loadAction=MTLLoadActionClear; a.clearColor=c.color; taken=YES;
                }
            }
        } else if (pass.depthAttachment.texture==c.texture && pass.depthAttachment.level==c.level &&
                   pass.depthAttachment.slice==c.slice) {
            if (c.flags&1) { pass.depthAttachment.loadAction=MTLLoadActionClear; pass.depthAttachment.clearDepth=c.depthValue; }
            if ((c.flags&2) && pass.stencilAttachment.texture==c.texture) {
                pass.stencilAttachment.loadAction=MTLLoadActionClear; pass.stencilAttachment.clearStencil=c.stencil;
            }
            if (!(c.flags&2) || pass.stencilAttachment.texture==c.texture) taken=YES;
        }
        if (taken) { g_clears_merged++; c.resource->clears--; } else [rest addObject:c];
    }
    g_pending_clears=rest;
}
static int command_error(void)
{
    @synchronized (g_queue) {
        if (!g_async_error[0]) return 1;
        failed(g_async_error); g_async_error[0]=0; return 0;
    }
}
/* iOS refuses GPU work of an app in the background: such a command buffer ends
 * with MTLCommandBufferErrorNotPermitted.  Commits therefore wait until the app
 * is back, and a buffer caught in the change only loses that frame's work. */
static pthread_mutex_t g_background_lock=PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t g_background_over=PTHREAD_COND_INITIALIZER;
static _Atomic int g_in_background;
static void watch_background(void)
{
    /* The names' values, so that this file needs no UIKit (it also builds for macOS). */
    static BOOL watching; if (watching) return;
    watching=YES;
    NSNotificationCenter *center=NSNotificationCenter.defaultCenter;
    [center addObserverForName:@"UIApplicationDidEnterBackgroundNotification" object:nil queue:nil usingBlock:^(NSNotification *n) {
        (void)n; atomic_store(&g_in_background,1); fprintf(stderr,"x2 Metal: in the background, GPU work waits\n");
    }];
    [center addObserverForName:@"UIApplicationWillEnterForegroundNotification" object:nil queue:nil usingBlock:^(NSNotification *n) {
        (void)n; pthread_mutex_lock(&g_background_lock);
        atomic_store(&g_in_background,0); pthread_cond_broadcast(&g_background_over);
        pthread_mutex_unlock(&g_background_lock);
    }];
}
static void wait_for_foreground(void)
{
    if (!atomic_load_explicit(&g_in_background,memory_order_relaxed)) return;
    pthread_mutex_lock(&g_background_lock);
    while (atomic_load(&g_in_background)) pthread_cond_wait(&g_background_over,&g_background_lock);
    pthread_mutex_unlock(&g_background_lock);
}
static BOOL refused_in_background(id<MTLCommandBuffer> done)
{
    if (done.error.code!=MTLCommandBufferErrorNotPermitted || ![done.error.domain isEqualToString:MTLCommandBufferErrorDomain]) return NO;
    static _Atomic int told;
    if (!atomic_exchange(&told,1)) fprintf(stderr,"x2 Metal: a command buffer was refused in the background\n");
    return YES;
}
static int flush(BOOL wait, enum x2_gpu_sync reason)
{
    BOOL measure = x2_perf_get_mode() == X2_PERF_FULL;
    /* These commits only mark a point of the stream; no one looks at a texture. */
    if (!hold_clears() || (reason!=X2_SYNC_QUERY_END && reason!=X2_SYNC_QUERY_READ && reason!=X2_SYNC_SPLIT)) flush_clears();
    end_render();
    if (g_cmd) {
        uint64_t serial = g_serial;
        uint64_t staging = g_open_staging;
        g_open_staging = 0;
        if (staging) x2_perf_adjust_memory(X2_PERF_COMMITTED_STAGING, (int64_t)staging);
        atomic_fetch_add_explicit(&g_pending_buffers, 1, memory_order_relaxed);
        [g_cmd addCompletedHandler:^(id<MTLCommandBuffer> done) {
            if (done.status==MTLCommandBufferStatusError && !refused_in_background(done)) @synchronized (g_queue) {
                if (!g_async_error[0]) snprintf(g_async_error,sizeof g_async_error,"%s",done.error.localizedDescription.UTF8String ?: "Metal command failed");
            }
            if (measure && x2_perf_get_mode() == X2_PERF_FULL) {
                CFTimeInterval start = done.GPUStartTime, end = done.GPUEndTime;
                if (start > 0 && end >= start)
                    atomic_fetch_add_explicit(&g_gpu_execution_ns, (uint64_t)((end - start) * 1e9), memory_order_relaxed);
            }
            if (staging) x2_perf_adjust_memory(X2_PERF_COMMITTED_STAGING, -(int64_t)staging);
            atomic_fetch_sub_explicit(&g_pending_buffers, 1, memory_order_relaxed);
            uint64_t seen=atomic_load(&g_completed);
            while (seen<serial && !atomic_compare_exchange_weak(&g_completed,&seen,serial)) {}
            if (atomic_load(&g_completion_waiters)) {
                pthread_mutex_lock(&g_completion_lock);
                pthread_cond_broadcast(&g_completion_changed);
                pthread_mutex_unlock(&g_completion_lock);
            }
        }];
        ft_commit(g_cmd,ft_frame());
        if (atomic_load_explicit(&x2_flight_state,memory_order_relaxed)==1) {
            uint64_t serial=g_serial;
            x2_flight_add('C',serial);
            [g_cmd addCompletedHandler:^(id<MTLCommandBuffer> done) {
                x2_flight_at('G',serial,(uint64_t)(done.GPUStartTime*1e9));
                x2_flight_at('g',serial,(uint64_t)(done.GPUEndTime*1e9));
            }];
        }
        wait_for_foreground();
        [g_cmd commit];
        g_last_cmd=g_cmd; g_cmd=nil; g_submits++; g_draws_since_commit=0;
        if (measure) g_perf_gpu.submits[reason]++;
    }
    if (wait && g_last_cmd) {
        uint64_t start=now_ns(); [g_last_cmd waitUntilCompleted];
        uint64_t elapsed=now_ns()-start;
        g_submit_ns+=elapsed;
        if (measure) g_perf_gpu.wait_ns[reason]+=elapsed;
    }
    return command_error();
}
static void take_perf(x2_perf_gpu *stats)
{
    BACKEND_LOCK;
    *stats = g_perf_gpu;
    memset(&g_perf_gpu, 0, sizeof g_perf_gpu);
    stats->allocated_bytes = g_device.currentAllocatedSize;
    stats->staging_bytes = g_open_staging + x2_perf_memory_bytes(X2_PERF_COMMITTED_STAGING);
    stats->pending_buffers = atomic_load_explicit(&g_pending_buffers, memory_order_relaxed);
    stats->execution_ns = atomic_exchange_explicit(&g_gpu_execution_ns, 0, memory_order_relaxed);
}
static BOOL pending(uint64_t serial) { return serial>atomic_load(&g_completed); }
static int wait_for_readback_writer(uint64_t serial)
{
    if (!pending(serial)) return command_error();
    /* A committed writer can complete independently of newer work in the
     * open buffer. Commit only when the writer itself is still open. */
    if (g_cmd && serial==g_serial && !flush(NO, X2_SYNC_READBACK)) return 0;
    uint64_t start=now_ns();
    pthread_mutex_lock(&g_completion_lock);
    atomic_fetch_add(&g_completion_waiters,1);
    while (pending(serial)) pthread_cond_wait(&g_completion_changed,&g_completion_lock);
    atomic_fetch_sub(&g_completion_waiters,1);
    pthread_mutex_unlock(&g_completion_lock);
    uint64_t elapsed=now_ns()-start;
    g_submit_ns+=elapsed;
    if (x2_perf_get_mode() == X2_PERF_FULL) g_perf_gpu.wait_ns[X2_SYNC_READBACK]+=elapsed;
    return command_error();
}

#define blit_encoder() (flush_clears(), blit_encoder_at(__LINE__))
/* For a transfer that touches only these resources (either may be nil). */
#define blit_encoder_for(a,b) (hold_clears()?settle(a)&settle(b):flush_clears(), blit_encoder_at(__LINE__))
static id<MTLBlitCommandEncoder> blit_encoder_at(unsigned line)
{
    end_render_at(line); id<MTLBlitCommandEncoder> blit=[command() blitCommandEncoder];
    if (!blit) failed("could not allocate Metal blit encoder");
    return blit;
}
/* D3D11 TIMESTAMP queries sampled on the GPU timeline.  A timestamp is "the
 * GPU reached this point of the stream".  Taking it from the completion of a
 * command buffer committed at End (the fallback) also counts the time the
 * render thread spends translating the following command lists into Metal --
 * work the PC does while recording deferred contexts, outside the GPU
 * timeline -- and costs a commit per query (Game A: 2 timestamps a frame read
 * as a 33-39 ms span against about 20 ms of GPU work; its periodic draw
 * distance changes turned out to follow frame rate, not this span, and frame
 * time did not change measurably).  Here End adds a tiny blit pass whose end is sampled
 * (stage-boundary counters), with no commit; ticks convert to ns against
 * sampleTimestamps.  The blit depends on nothing, so a tile GPU may finish it
 * while the previous pass still runs: a stamp can be early by up to that
 * pass's tail. */
enum { TS_SLOTS=4096 };
static id<MTLCounterSampleBuffer> g_ts_buffer;
static BOOL g_ts_tried;
static uint32_t g_ts_next;
static MTLTimestamp g_ts_cpu0, g_ts_gpu0, g_ts_cal_cpu;
static double g_ts_ratio=1.0;
static BOOL ts_init(void)
{
    if (g_ts_tried) return g_ts_buffer!=nil;
    g_ts_tried=YES;
    const char *e=getenv("X2_TIMESTAMP_COMMIT");
    if (e && e[0]=='1') return NO;                       /* diagnostic: old completion-time stamps */
    if (![g_device supportsCounterSampling:MTLCounterSamplingPointAtStageBoundary]) {
        fprintf(stderr,"x2 Metal: timestamp queries use command completion (no stage-boundary sampling)\n"); return NO;
    }
    id<MTLCounterSet> set=nil;
    for (id<MTLCounterSet> cs in g_device.counterSets) if ([cs.name isEqualToString:MTLCommonCounterSetTimestamp]) set=cs;
    if (!set) { fprintf(stderr,"x2 Metal: timestamp queries use command completion (no timestamp counter set)\n"); return NO; }
    MTLCounterSampleBufferDescriptor *d=[MTLCounterSampleBufferDescriptor new];
    d.counterSet=set; d.storageMode=MTLStorageModeShared; d.sampleCount=TS_SLOTS;
    NSError *err=nil;
    g_ts_buffer=[g_device newCounterSampleBufferWithDescriptor:d error:&err];
    if (!g_ts_buffer) { fprintf(stderr,"x2 Metal: timestamp sample buffer: %s\n",err.localizedDescription.UTF8String); return NO; }
    [g_device sampleTimestamps:&g_ts_cpu0 gpuTimestamp:&g_ts_gpu0];
    g_ts_cal_cpu=g_ts_cpu0;
    return YES;
}
static uint64_t ts_ns(uint64_t tick)
{
    MTLTimestamp cpu=clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    if (cpu-g_ts_cal_cpu>1000000000ull) {            /* refine the tick rate about once a second */
        MTLTimestamp c1, g1; [g_device sampleTimestamps:&c1 gpuTimestamp:&g1];
        if (g1>g_ts_gpu0 && c1>g_ts_cpu0) g_ts_ratio=(double)(c1-g_ts_cpu0)/(double)(g1-g_ts_gpu0);
        g_ts_cal_cpu=cpu;
    }
    double d=((double)tick-(double)g_ts_gpu0)*g_ts_ratio;
    return (uint64_t)((double)g_ts_cpu0+d);
}
static int ts_mark(X2MetalQuery *q)
{
    NSUInteger k=g_ts_next++%TS_SLOTS;
    if (!hold_clears()) flush_clears();
    end_render_at(__LINE__);
    MTLBlitPassDescriptor *d=[MTLBlitPassDescriptor blitPassDescriptor];
    MTLBlitPassSampleBufferAttachmentDescriptor *a=d.sampleBufferAttachments[0];
    a.sampleBuffer=g_ts_buffer; a.startOfEncoderSampleIndex=MTLCounterDontSample; a.endOfEncoderSampleIndex=k;
    id<MTLBlitCommandEncoder> e=[command() blitCommandEncoderWithDescriptor:d];
    if (!e) return failed("could not allocate Metal blit encoder for a timestamp");
    [e fillBuffer:g_query_marker range:NSMakeRange(0,4) value:0]; [e endEncoding];
    q.sample=(NSInteger)k; q.endSerial=g_serial; q.command=g_cmd;
    return 1;
}
static void *create_query(uint32_t type)
{
    @autoreleasepool {
        if (type!=0 && type!=1 && type!=2 && type!=3 && type!=5) { failed("unsupported GPU query type"); return NULL; }
        if (!g_query_marker) g_query_marker=[g_device newBufferWithLength:4 options:MTLResourceStorageModeShared];
        if (!g_query_marker) { failed("query marker buffer allocation failed"); return NULL; }
        if (type==1 || type==5) {
            if (![g_device supportsFamily:MTLGPUFamilyApple3] && ![g_device supportsFamily:MTLGPUFamilyMac1]) {
                failed("GPU does not support counting visibility queries"); return NULL;
            }
        }
        if (!g_active_queries) g_active_queries=[NSMutableArray array];
        X2MetalQuery *q=[X2MetalQuery new]; q.type=type; q.sample=-1;
        return (void *)CFBridgingRetain(q);
    }
}
static void destroy_query(void *handle)
{
    if (!handle) return;
    X2MetalQuery *q=CFBridgingRelease(handle); [g_active_queries removeObjectIdenticalTo:q]; g_active_n=(unsigned)g_active_queries.count;
}
static int begin_query(void *handle)
{
    BACKEND_LOCK;
    @autoreleasepool {
        X2MetalQuery *q=(__bridge X2MetalQuery *)handle;
        if (!q || q.active || (q.type!=1 && q.type!=3 && q.type!=5)) return failed("query Begin requires an inactive range query");
        q.active=YES; q.ready=NO; q.samples=0; q.disjoint=NO; q.slots=[NSMutableData data]; q.command=nil;
        if (q.type==1 || q.type==5) { [g_active_queries addObject:q]; g_active_n=(unsigned)g_active_queries.count; }
        return 1;
    }
}
static int end_query(void *handle)
{
    BACKEND_LOCK;
    @autoreleasepool {
        X2MetalQuery *q=(__bridge X2MetalQuery *)handle;
        if (!q || ((q.type==1 || q.type==3 || q.type==5) && !q.active)) return failed("query End requires Begin for this query type");
        if (q.type==1 || q.type==5) {
            [g_active_queries removeObjectIdenticalTo:q]; g_active_n=(unsigned)g_active_queries.count;
            /* The newest command buffer, open or already committed: the
             * query's draws are in it or in an earlier one.  (0 when no
             * buffer was open made a query whose draws were committed but
             * not yet executed read as complete, with every slot still 0:
             * the game culled objects it thought hidden -- distant geometry
             * flickered.) */
            q.endSerial=g_serial;
        } else if (q.type==2 && ts_init()) {
            if (!ts_mark(q)) return 0;
        } else if (q.type==3 && ts_init()) {
            /* DISJOINT carries no GPU value (frequency 1e9, never disjoint):
             * it only has to read as pending until the GPU passes End. */
            q.endSerial=g_serial; q.command=nil; q.sample=-1;
        } else {
            /* Commit without waiting, so the command buffer's completion
             * marks this point of the stream. Metal timestamps are
             * monotonic, so a disjoint interval never occurs. */
            id<MTLBlitCommandEncoder> encoder=blit_encoder_for(nil,nil); if (!encoder) return 0;
            [encoder fillBuffer:g_query_marker range:NSMakeRange(0,4) value:0]; [encoder endEncoding];
            q.command=g_cmd; q.sample=-1;
            if (!flush(NO, X2_SYNC_QUERY_END)) return 0;
        }
        q.active=NO; q.ready=YES; return 1;
    }
}
/* Returns 1 with data written, 2 while the GPU has not reached End (D3D11
 * S_FALSE), 0 on error. A null data pointer only polls. As GetData without
 * DONOTFLUSH does, a result still in the open command buffer is committed. */
/* Occlusion results read since the last report: how many were zero, and how
 * many small (1..16 samples; engines commonly treat "a few samples" as
 * occluded).  X2_OCCLUSION_ALL_VISIBLE=1 (diagnostic) reports every occlusion
 * query as fully visible -- a count of at least 1<<20, since a game may compare
 * the count against a threshold rather than against zero: geometry that
 * appears only with it set is culled by our results. */
static uint64_t g_occ_reads, g_occ_zero, g_occ_small, g_occ_nodraw;   /* nodraw: no draw recorded between Begin and End */
/* Visibility slots of the draws X2_OCC_TRACE printed; their queries' results are printed when read. */
static uint32_t g_occ_trace_slots[64]; static unsigned g_occ_trace_nslots;
/* Per visibility slot: samples x2_occlusion_count counted for that draw, and
 * whether the draw was counted that way (then Metal's value is not used). */
static id<MTLBuffer> g_occ_counts;
static uint8_t g_occ_ours[65536];
static int read_query_inner(void *handle,void *data,uint32_t size)
{
    X2MetalQuery *q=(__bridge X2MetalQuery *)handle;
    uint32_t expected=q.type==3?16:(q.type==0 || q.type==5)?4:8;
    if (!q || !q.ready || (data && size!=expected)) return failed("query data is not ready or has the wrong size");
    if (q.type==1 || q.type==5) {
        if (g_cmd && q.endSerial==g_serial && !flush(NO, X2_SYNC_QUERY_READ)) return 0;
        if (pending(q.endSerial)) return 2;
        uint64_t samples=0; const uint32_t *slot=q.slots.bytes;
        for (NSUInteger i=0;i<q.slots.length/4;i++) {
            uint64_t v; memcpy(&v,(const uint8_t *)g_visibility.contents+slot[i]*8,8);
            samples+=g_occ_ours[slot[i]]?((const uint32_t *)g_occ_counts.contents)[slot[i]]:v;
        }
        X2_ENV_ONCE(all_visible, "X2_OCCLUSION_ALL_VISIBLE");
        if (all_visible && samples<(1u<<20)) samples=1u<<20;
        q.samples=samples;
        if (data && g_occ_trace_nslots) {
            for (NSUInteger i=0;i<q.slots.length/4;i++) for (unsigned k=0;k<g_occ_trace_nslots;k++)
                if (slot[i]==g_occ_trace_slots[k]) {
                    fprintf(stderr,"x2 Metal: traced query #%u slot %u draws %lu samples %llu\n",k,slot[i],(unsigned long)(q.slots.length/4),(unsigned long long)samples);
                    g_occ_trace_slots[k]=UINT32_MAX;
                }
        }
        if (data) {
            g_occ_reads++;
            if (!q.slots.length) g_occ_nodraw++;
            else if (!samples) g_occ_zero++;
            else if (samples<=16) g_occ_small++;
        }
    } else if ((q.type==2 && q.sample>=0) || (q.type==3 && !q.command)) {
        if (g_cmd && q.endSerial==g_serial && !flush(NO, X2_SYNC_QUERY_READ)) return 0;
        if (pending(q.endSerial)) return 2;
        if (q.type==2) {
            NSData *r=[g_ts_buffer resolveCounterRange:NSMakeRange((NSUInteger)q.sample,1)];
            uint64_t t=r.length>=sizeof(MTLCounterResultTimestamp)?((const MTLCounterResultTimestamp *)r.bytes)->timestamp:MTLCounterErrorValue;
            if (t!=MTLCounterErrorValue && t) q.stamp=ts_ns(t);
            else {
                double time=q.command.GPUEndTime;
                if (!isfinite(time) || time<=0 || time>=18446744073.0) return failed("GPU timestamp sample and completion time are unavailable");
                q.stamp=(uint64_t)(time*1000000000.0+0.5);
            }
        }
    } else if (q.command) {
        if (q.command.status<MTLCommandBufferStatusCompleted) return 2;
        if (q.command.status==MTLCommandBufferStatusError) return failed("GPU query command failed");
        double time=q.command.GPUEndTime;
        if (!isfinite(time) || time<=0 || time>=18446744073.0) return failed("GPU completion timestamp is unavailable or out of range");
        q.stamp=(uint64_t)(time*1000000000.0+0.5);
    }
    if (!data) return 1;
    memset(data,0,size);
    uint64_t result=q.type==2?q.stamp:q.type==3?1000000000ull:q.type==0?1:q.type==5?(q.samples!=0):q.samples;
    memcpy(data,&result,size<8?size:8);
    if (q.type==3) { uint32_t disjoint=q.disjoint; memcpy((char *)data+8,&disjoint,4); }
    return 1;
}
/* Guest threads have no autorelease pool of their own: without this one the
 * temporaries of every query read stayed allocated until the thread ended
 * (about 30 blocks, 2 KB, per frame). */
static int read_query(void *handle,void *data,uint32_t size)
{
    BACKEND_LOCK;
    @autoreleasepool { return read_query_inner(handle,data,size); }
}
static MTLPixelFormat pixel_format(uint32_t format)
{
    switch (format) {
    case 2: return MTLPixelFormatRGBA32Float;
    case 10: return MTLPixelFormatRGBA16Float;
    case 16: return MTLPixelFormatRG32Float;
    case 19: case 20: return MTLPixelFormatDepth32Float_Stencil8;
    case 21: case 39: return MTLPixelFormatR32Float;
    case 22: return MTLPixelFormatR8Uint;
    case 24: return MTLPixelFormatRGB10A2Unorm;
    case 26: return MTLPixelFormatRG11B10Float;
    case 27: case 28: return MTLPixelFormatRGBA8Unorm;
    case 29: return MTLPixelFormatRGBA8Unorm_sRGB;
    case 30: return MTLPixelFormatRGBA8Uint;
    case 31: return MTLPixelFormatRGBA8Snorm;
    case 32: return MTLPixelFormatRGBA8Sint;
    case 34: return MTLPixelFormatRG16Float;
    case 35: return MTLPixelFormatRG16Unorm;
    case 36: return MTLPixelFormatRG16Uint;
    case 37: return MTLPixelFormatRG16Snorm;
    case 38: return MTLPixelFormatRG16Sint;
    case 40: return MTLPixelFormatDepth32Float;
    case 41: return MTLPixelFormatR32Float;
    case 42: return MTLPixelFormatR32Uint;
    case 43: return MTLPixelFormatR32Sint;
    case 44: case 45: return MTLPixelFormatDepth32Float_Stencil8;
    case 46: return MTLPixelFormatR32Float;
    case 47: return MTLPixelFormatR8Uint;
    case 49: return MTLPixelFormatRG8Unorm;
    case 50: return MTLPixelFormatRG8Uint;
    case 51: return MTLPixelFormatRG8Snorm;
    case 52: return MTLPixelFormatRG8Sint;
    case 54: return MTLPixelFormatR16Float;
    case 53: return MTLPixelFormatR16Unorm;
    case 55: return MTLPixelFormatDepth16Unorm;
    case 56: return MTLPixelFormatR16Unorm;
    case 57: return MTLPixelFormatR16Uint;
    case 58: return MTLPixelFormatR16Snorm;
    case 61: return MTLPixelFormatR8Unorm;
    case 62: return MTLPixelFormatR8Uint;
    case 63: return MTLPixelFormatR8Snorm;
    case 64: return MTLPixelFormatR8Sint;
    case 65: return MTLPixelFormatA8Unorm;
    /* Typeless BC1/2/3/7 are stored as the linear variant; their sRGB views are
     * format views of the same blocks.  Typeless BC4/5/6H stay on the decoding
     * fallback (their signed views reinterpret the blocks). */
    case 70: return MTLPixelFormatBC1_RGBA;
    case 73: return MTLPixelFormatBC2_RGBA;
    case 76: return MTLPixelFormatBC3_RGBA;
    case 97: return MTLPixelFormatBC7_RGBAUnorm;
    case 71: return MTLPixelFormatBC1_RGBA;
    case 72: return MTLPixelFormatBC1_RGBA_sRGB;
    case 74: return MTLPixelFormatBC2_RGBA;
    case 75: return MTLPixelFormatBC2_RGBA_sRGB;
    case 77: return MTLPixelFormatBC3_RGBA;
    case 78: return MTLPixelFormatBC3_RGBA_sRGB;
    case 80: return MTLPixelFormatBC4_RUnorm;
    case 81: return MTLPixelFormatBC4_RSnorm;
    case 83: return MTLPixelFormatBC5_RGUnorm;
    case 84: return MTLPixelFormatBC5_RGSnorm;
    case 87: case 88: case 90: case 92: return MTLPixelFormatBGRA8Unorm;
    case 91: case 93: return MTLPixelFormatBGRA8Unorm_sRGB;
    case 95: return MTLPixelFormatBC6H_RGBUfloat;
    case 96: return MTLPixelFormatBC6H_RGBFloat;
    case 98: return MTLPixelFormatBC7_RGBAUnorm;
    case 99: return MTLPixelFormatBC7_RGBAUnorm_sRGB;
    default: return MTLPixelFormatInvalid;
    }
}
/* Same block layout as the D3D front end, in bytes. */
static unsigned block_width(uint32_t format) { return x2_bc_family(format) ? 4 : 1; }
static unsigned pixel_bytes(uint32_t format)
{
    if (format == 2) return 16;
    if (format == 10 || format == 16 || (format>=19 && format<=22)) return 8;
    if (format == 49 || format == 53 || format == 54 || format == 55 || format == 56 || format == 57 || format == 58) return 2;
    if (format == 61 || format == 62 || format == 65) return 1;
    if (block_width(format) == 4) return x2_bc_block_bytes(format);
    return 4;
}
static BOOL is_depth_format(MTLPixelFormat format)
{
    return format==MTLPixelFormatDepth16Unorm || format==MTLPixelFormatDepth32Float ||
           format==MTLPixelFormatDepth32Float_Stencil8;
}

static void make_readback_texture(X2MetalResource *r, MTLPixelFormat pixel)
{
    x2_gpu_desc d=r.desc;
    if (d.usage!=3 || d.cpu!=0x20000 || d.bind || d.misc || d.kind!=3 ||
        !d.width || !d.height || d.depth!=1 || d.samples!=1 || d.mips!=1 || d.array!=1 ||
        !g_device.hasUnifiedMemory || x2_bc_family(d.format) || is_depth_format(pixel)) return;
    /* Leave depth/stencil views and formats without byte-identical CPU
     * transfer layouts on the existing format-conversion path. */
    if (d.format==21 || d.format==22 || d.format==46 || d.format==47 ||
        (d.format>=50 && d.format<=52) || d.format==63 || d.format==64) return;
    NSUInteger alignment=[g_device minimumLinearTextureAlignmentForPixelFormat:pixel];
    NSUInteger row=(NSUInteger)d.width*pixel_bytes(d.format);
    if (!alignment || row>NSUIntegerMax-(alignment-1)) return;
    NSUInteger pitch=(row+alignment-1)/alignment*alignment;
    if (pitch>g_device.maxBufferLength/d.height) return;
    id<MTLBuffer> buffer=[g_device newBufferWithLength:pitch*d.height options:MTLResourceStorageModeShared];
    if (!buffer) return;
    MTLTextureDescriptor *td=[MTLTextureDescriptor texture2DDescriptorWithPixelFormat:pixel
                                                                      width:d.width height:d.height mipmapped:NO];
    td.storageMode=MTLStorageModeShared;
    td.usage=MTLTextureUsagePixelFormatView;
    id<MTLTexture> texture=[buffer newTextureWithDescriptor:td offset:0 bytesPerRow:pitch];
    if (!texture) return;
    if (!d.initialized) memset(buffer.contents,0,buffer.length);
    r.texture=texture;
    r.readbackBuffer=buffer;
    r.readbackPitch=pitch;
}

static void mark_texture_write(X2MetalResource *r)
{
    if (r.readbackBuffer || (g_readback_trace && r.desc.usage==3 && (r.desc.cpu&0x20000))) {
        r.writeSerial=g_serial;
        r.readbackWriteFrame=g_readback_frame;
    }
}

static void subresource(__unsafe_unretained X2MetalResource *r, uint32_t sub, NSUInteger *mip, NSUInteger *slice)
{ *mip = sub % r->_desc.mips; *slice = sub / r->_desc.mips; }
static MTLSize size_of(__unsafe_unretained X2MetalResource *r, NSUInteger mip)
{
    if (!r) return MTLSizeMake(1,1,1);
    const x2_gpu_desc *d = &r->_desc;
    return MTLSizeMake(MAX(1u, d->width >> mip), MAX(1u, d->height >> mip), MAX(1u, d->depth >> mip));
}
/* DXGI typeless formats: the only resources whose views may use another
 * format (a fully typed resource's views must use its own format). */
static BOOL dxgi_typeless(uint32_t f)
{
    switch (f) {
    case 1: case 5: case 9: case 15: case 19: case 23: case 27: case 33: case 39: case 44: case 48: case 53: case 60:
    case 70: case 73: case 76: case 79: case 82: case 87: case 88: case 90: case 92: case 94: case 97: return YES;
    default: return NO;
    }
}
/* Only typeless textures get MTLTextureUsagePixelFormatView.  On Apple GPUs
 * the flag can disable optimizations such as lossless compression (Apple's
 * documentation), and every render pass loads and stores its attachments
 * (about 1.4 GB per frame in one title; measured on M5: GPU busy -7%).  A
 * D3D11 resource of a typed format only has views of that format.
 * X2_FORMAT_VIEW_ALL=1 sets the flag on every texture (comparison).
 * view_format_check logs a view that changes the format of a texture
 * without the flag; Metal does not allow it. */
static BOOL format_view_all(void)
{
    static int on=-1;
    if (on<0) { const char *e=getenv("X2_FORMAT_VIEW_ALL"); on=e && e[0]=='1'; }
    return on;
}
static void view_format_check(id<MTLTexture> t, MTLPixelFormat f, const char *site)
{
    if (!t || f==t.pixelFormat || (t.usage&MTLTextureUsagePixelFormatView)) return;
    static uint32_t seen[64]; static unsigned n;
    uint32_t key=(uint32_t)t.pixelFormat<<16|(uint32_t)f;
    for (unsigned i=0;i<n;i++) if (seen[i]==key) return;
    if (n<64) seen[n++]=key;
    fprintf(stderr,"x2 Metal: format view %lu -> %lu at %s on a texture without PixelFormatView\n",(unsigned long)t.pixelFormat,(unsigned long)f,site);
}
static id<MTLTexture> make_texture(const x2_gpu_desc *d, uint32_t format)
{
    MTLTextureDescriptor *td = [MTLTextureDescriptor new];
    td.pixelFormat = pixel_format(format); td.width = d->width; td.height = d->height; td.depth = d->depth;
    if (d->bind&0x40) {
        if (format==39) td.pixelFormat=MTLPixelFormatDepth32Float;
        if (format==53) td.pixelFormat=MTLPixelFormatDepth16Unorm;
    }
    td.mipmapLevelCount = d->mips; td.arrayLength = d->array; td.sampleCount = d->samples;
    td.textureType = d->kind == 2 ? (d->array > 1 ? MTLTextureType1DArray : MTLTextureType1D) :
        d->kind == 4 ? MTLTextureType3D : d->samples > 1 ?
        (d->array > 1 ? MTLTextureType2DMultisampleArray : MTLTextureType2DMultisample) :
        d->array > 1 ? MTLTextureType2DArray : MTLTextureType2D;
    if (d->misc&4) { td.textureType=d->array==6?MTLTextureTypeCube:MTLTextureTypeCubeArray; td.arrayLength=d->array/6; }
    td.storageMode = MTLStorageModePrivate;
    /* PixelFormatView turns off lossless compression on some devices, so only
     * textures that get views in another format carry it: typeless color
     * formats.  Depth-stencil textures never do: depth-plane SRVs sample the
     * depth texture in its own format, stencil SRVs are copied
     * (depth_texture_for_view), DSVs use the texture itself.
     * X2_DEPTH_FORMAT_VIEW=1 keeps the usage on depth textures (comparison). */
    X2_ENV_ONCE(depth_view_env, "X2_DEPTH_FORMAT_VIEW");
    BOOL depth_view=(d->bind&0x40) && depth_view_env && depth_view_env[0]=='1';
    td.usage = MTLTextureUsagePixelFormatView;
    if (!format_view_all() && !depth_view && (!dxgi_typeless(d->format) || (d->bind&0x40))) td.usage = 0;
    /* Presentation may sample a color render target even when the guest did
     * not request a shader-resource view of its swapchain buffer. */
    if (d->bind & (8 | 0x20)) td.usage |= MTLTextureUsageShaderRead;
    if (d->bind & (0x20 | 0x40)) td.usage |= MTLTextureUsageRenderTarget;
    if (d->bind & 0x80) td.usage |= MTLTextureUsageShaderWrite | MTLTextureUsageShaderRead;
    return [g_device newTextureWithDescriptor:td];
}
static BOOL is_depth(id<MTLTexture> texture);
static BOOL has_stencil(id<MTLTexture> texture);
/* Resources created without initial data read as zero on Windows drivers,
 * and games depend on it (DXVK's D3D11Initializer clears them the same way);
 * Metal leaves new private textures undefined. Renderable textures get a
 * clear pass per level, slice and depth plane, others a copy from a zero
 * buffer; both are ordered before any later upload in the open command buffer. */
static int zero_texture(X2MetalResource *r)
{
    id<MTLTexture> t=r.texture;
    NSUInteger slices=t.arrayLength*(t.textureType==MTLTextureTypeCube || t.textureType==MTLTextureTypeCubeArray ? 6 : 1);
    if ((t.usage & MTLTextureUsageRenderTarget) && t.textureType!=MTLTextureType1D && t.textureType!=MTLTextureType1DArray) {
        flush_clears();
        end_render();
        for (NSUInteger mip=0;mip<t.mipmapLevelCount;mip++) {
            NSUInteger planes=t.textureType==MTLTextureType3D ? MAX((NSUInteger)1,t.depth>>mip) : 1;
            for (NSUInteger slice=0;slice<slices;slice++) for (NSUInteger plane=0;plane<planes;plane++) {
                MTLRenderPassDescriptor *pass=[MTLRenderPassDescriptor renderPassDescriptor];
                if (is_depth(t)) {
                    pass.depthAttachment.texture=t; pass.depthAttachment.level=mip; pass.depthAttachment.slice=slice;
                    pass.depthAttachment.loadAction=MTLLoadActionClear; pass.depthAttachment.clearDepth=0;
                    pass.depthAttachment.storeAction=MTLStoreActionStore;
                    if (has_stencil(t)) {
                        pass.stencilAttachment.texture=t; pass.stencilAttachment.level=mip; pass.stencilAttachment.slice=slice;
                        pass.stencilAttachment.loadAction=MTLLoadActionClear; pass.stencilAttachment.clearStencil=0;
                        pass.stencilAttachment.storeAction=MTLStoreActionStore;
                    }
                } else {
                    MTLRenderPassColorAttachmentDescriptor *a=pass.colorAttachments[0];
                    a.texture=t; a.level=mip; a.slice=slice; a.depthPlane=plane;
                    a.loadAction=MTLLoadActionClear; a.clearColor=MTLClearColorMake(0,0,0,0); a.storeAction=MTLStoreActionStore;
                }
                id<MTLRenderCommandEncoder> encoder=[command() renderCommandEncoderWithDescriptor:pass];
                if (!encoder) return failed("could not allocate a zero-fill render encoder");
                [encoder endEncoding];
            }
        }
        return 1;
    }
    unsigned bw=block_width(r.desc.format), unit=pixel_bytes(r.desc.format);
    MTLSize top=size_of(r,0);
    NSUInteger pitch=(top.width+bw-1)/bw*unit, image=pitch*((top.height+bw-1)/bw);
    id<MTLBuffer> zero=[g_device newBufferWithLength:image*top.depth options:MTLResourceStorageModeShared];
    if (!zero) return failed("zero-fill staging allocation failed");
    memset(zero.contents,0,zero.length);
    id<MTLBlitCommandEncoder> blit=blit_encoder(); if (!blit) return 0;
    g_open_staging += zero.length;
    for (NSUInteger mip=0;mip<t.mipmapLevelCount;mip++) {
        MTLSize size=size_of(r,mip);
        NSUInteger row=(size.width+bw-1)/bw*unit, rows=(size.height+bw-1)/bw;
        for (NSUInteger slice=0;slice<slices;slice++)
            [blit copyFromBuffer:zero sourceOffset:0 sourceBytesPerRow:row sourceBytesPerImage:row*rows sourceSize:size
                       toTexture:t destinationSlice:slice destinationLevel:mip destinationOrigin:MTLOriginMake(0,0,0)];
    }
    [blit endEncoding];
    return 1;
}
static BOOL is_depth(id<MTLTexture> texture)
{ return is_depth_format(texture.pixelFormat); }
static BOOL has_stencil(id<MTLTexture> texture)
{ return texture.pixelFormat==MTLPixelFormatDepth32Float_Stencil8; }
static BOOL is_depth24(__unsafe_unretained X2MetalResource *r) { return r && (r->_desc.format==44 || r->_desc.format==45); }
static void *create_resource(const x2_gpu_desc *d)
{
    @autoreleasepool {
        static dispatch_once_t reported;
        dispatch_once(&reported, ^{
            fprintf(stderr,"x2 Metal: device=%s arch=%s unified=%d BC=%d recommended=%llu maxBuffer=%llu\n",
                g_device.name.UTF8String,g_device.architecture.name.UTF8String,(int)g_device.hasUnifiedMemory,(int)g_device.supportsBCTextureCompression,
                (unsigned long long)g_device.recommendedMaxWorkingSetSize,(unsigned long long)g_device.maxBufferLength);
        });
        X2MetalResource *r = [X2MetalResource new]; r.desc = *d;
        if (d->kind == 1) {
            /* Constant buffers start at their D3D size rounded up to 256
             * bytes.  D3D11 reads past the bound range as zero; a shader that
             * declares more (dynamic indexing declares the full 64 KiB) makes
             * bind_stage grow the buffer's storage once (grow_constants).
             * D3D-visible sizes and transfers use desc.width. */
            NSUInteger length=(d->bind&4)?((NSUInteger)d->width+255)&~(NSUInteger)255:d->width;
            r.buffer = [g_device newBufferWithLength:length options:MTLResourceStorageModeShared];
            r.storageLength=length; r->bufferLength=length;
            if (!r.buffer) { failed("Metal buffer allocation failed"); return NULL; }
            if (length>d->width) memset((uint8_t *)r.buffer.contents+d->width,0,length-d->width);
            if (!d->initialized) memset(r.buffer.contents,0,d->width);
        } else {
            /* A scalar fragment depth replaces all samples. Until the shader
             * adapter has a verified sample-frequency path, reject MS D24. */
            if (is_depth24(r) && d->samples!=1) { failed("multisampled D24 requires per-sample quantization"); return NULL; }
            if (d->misc&4) {
                if (d->kind!=3 || d->array%6 || d->samples!=1 || d->width!=d->height) { failed("invalid cube texture resource"); return NULL; }
            }
            if (![g_device supportsTextureSampleCount:d->samples]) { failed("unsupported texture sample count"); return NULL; }
            /* Typeless BC4/5/6 can have signed and unsigned views of the same
             * blocks: keep separate decoded interpretations even on BC GPUs.
             * Typeless BC1/2/3/7 only have linear and sRGB views, which are
             * format views of a native BC texture (pixel_format). */
            uint32_t family=x2_bc_family(d->format);
            r.bcFallback=family && (!g_device.supportsBCTextureCompression ||
                                    (x2_bc_typeless(d->format) && (family==4 || family==5 || family==6)));
            if (r.bcFallback) {
                atomic_fetch_add(&g_bc_textures,1);
                if (d->samples!=1 || (d->bind&(0x20|0x40|0x80))) { failed("BC textures cannot be multisampled or GPU writable"); return NULL; }
                r.bcBlocks=[NSMutableArray array]; r.bcTextures=[NSMutableDictionary dictionary];
                for (NSUInteger i=0;i<(NSUInteger)d->mips*d->array;i++) [r.bcBlocks addObject:NSNull.null];
            } else {
                MTLPixelFormat pixel=pixel_format(d->format);
                if (pixel==MTLPixelFormatInvalid) { snprintf(g_error,sizeof g_error,"unsupported DXGI format %u",d->format); return NULL; }
                make_readback_texture(r,pixel);
                if (!r.texture) r.texture=make_texture(d,d->format);
                if (!r.texture) { failed("Metal texture allocation failed"); return NULL; }
                if (!d->initialized && !r.readbackBuffer) {
                    BACKEND_LOCK;
                    if (!zero_texture(r)) return NULL;
                }
            }
        }
        /* BC fallback textures are counted by the BC totals instead. */
        if (d->kind==1) {
            r.memKind=(d->bind&4)?X2_MEM_CBUFFER:X2_MEM_BUFFER; r.memBytes=r.buffer.allocatedSize;
            if (r.memKind==X2_MEM_CBUFFER) atomic_fetch_add(&g_cb_d3d_bytes,d->width);
        } else if (r.texture) {
            r.memKind=(d->bind&(0x20|0x40|0x80))?X2_MEM_TARGET:X2_MEM_TEXTURE;
            r.memBytes=r.readbackBuffer?r.readbackBuffer.allocatedSize:r.texture.allocatedSize;
        }
        r->pixel=r->_texture?r->_texture.pixelFormat:MTLPixelFormatInvalid;
        r.memCounted=r.memBytes!=0;
        if (r.memCounted) mem_add(r.memKind,(int64_t)r.memBytes,1);
        return (void *)CFBridgingRetain(r);
    }
}
static void destroy_resource(void *handle)
{
    if (!handle) return;
    id object=CFBridgingRelease(handle);
    (void)object;
}
/* Unlinked while the D3D object still holds it: whatever finds a buffer
 * through its chunk (trim_chunks) may retain it. */
static void drop_chunk(X2MetalResource *r);
static void forget_targets(void);
static void destroy_storage(void *handle)
{
    if (!handle) return;
    X2MetalResource *r=(__bridge X2MetalResource *)handle;
    if (r->chunk) drop_chunk(r);
    forget_targets();
    destroy_resource(handle);
}

static int texture_region(X2MetalResource *r, uint32_t sub, const x2_gpu_box *box,
                          MTLOrigin *origin, MTLSize *size)
{
    if (sub>=(NSUInteger)r.desc.mips*r.desc.array) return failed("texture subresource out of bounds");
    MTLSize full=size_of(r,sub%r.desc.mips);
    *origin=MTLOriginMake(box?box->left:0,box?box->top:0,box?box->front:0);
    if (box && (box->right<box->left || box->bottom<box->top || box->back<box->front ||
                box->right>full.width || box->bottom>full.height || box->back>full.depth))
        return failed("texture region out of bounds");
    *size=box?MTLSizeMake(box->right-box->left,box->bottom-box->top,box->back-box->front):full;
    if (x2_bc_family(r.desc.format) && (origin->x%4 || origin->y%4 ||
        ((origin->x+size->width)%4 && origin->x+size->width!=full.width) ||
        ((origin->y+size->height)%4 && origin->y+size->height!=full.height)))
        return failed("BC texture region is not aligned to its blocks or mip edge");
    return 1;
}
static NSMutableData *bc_blocks(X2MetalResource *r, uint32_t sub)
{
    if (sub>=r.bcBlocks.count) { failed("BC subresource out of bounds"); return nil; }
    if (r.bcBlocks[sub]==NSNull.null) {
        MTLSize size=size_of(r,sub%r.desc.mips);
        NSUInteger row=((size.width+3)/4)*x2_bc_block_bytes(r.desc.format), rows=(size.height+3)/4;
        if (row>NSUIntegerMax/rows || row*rows>NSUIntegerMax/size.depth) { failed("BC texture size overflow"); return nil; }
        r.bcBlocks[sub]=[NSMutableData dataWithLength:row*rows*size.depth];
        r.bcCpuBytes+=row*rows*size.depth; atomic_fetch_add(&g_bc_cpu_bytes,row*rows*size.depth);
    }
    return r.bcBlocks[sub];
}
static int upload_plane(id<MTLTexture> texture, NSUInteger mip, NSUInteger slice, MTLOrigin origin,
                         MTLSize size, id<MTLBuffer> staging, NSUInteger pitch, NSUInteger image, MTLBlitOption options)
{
    id<MTLBlitCommandEncoder> blit=blit_encoder(); if (!blit) return 0;
    [blit copyFromBuffer:staging sourceOffset:0 sourceBytesPerRow:pitch sourceBytesPerImage:image sourceSize:size
              toTexture:texture destinationSlice:slice destinationLevel:mip destinationOrigin:origin options:options];
    g_open_staging += staging.length;
    [blit endEncoding]; return 1;
}
static int upload_staging(id<MTLTexture> texture, NSUInteger mip, NSUInteger slice, MTLOrigin origin,
                          MTLSize size, id<MTLBuffer> staging, NSUInteger pitch, NSUInteger image)
{ return upload_plane(texture,mip,slice,origin,size,staging,pitch,image,MTLBlitOptionNone); }
static id<MTLBuffer> download_plane(X2MetalResource *r, uint32_t sub, NSUInteger unit, MTLBlitOption options)
{
    NSUInteger mip,slice; subresource(r,sub,&mip,&slice); MTLSize size=size_of(r,mip);
    NSUInteger pitch=(size.width*unit+255)&~(NSUInteger)255, image=pitch*size.height;
    id<MTLBuffer> staging=[g_device newBufferWithLength:image*size.depth options:MTLResourceStorageModeShared];
    if (!staging) { failed("depth readback staging allocation failed"); return nil; }
    id<MTLBlitCommandEncoder> blit=blit_encoder(); if (!blit) return nil;
    live_read(r.texture); [blit copyFromTexture:r.texture sourceSlice:slice sourceLevel:mip sourceOrigin:MTLOriginMake(0,0,0) sourceSize:size
                toBuffer:staging destinationOffset:0 destinationBytesPerRow:pitch destinationBytesPerImage:image options:options];
    g_open_staging += staging.length;
    [blit endEncoding]; return flush(YES, X2_SYNC_READBACK)?staging:nil;
}
static int upload(void *handle, uint32_t sub, const x2_gpu_box *box, const void *bytes, uint32_t row, uint32_t depth);
/* The depth target of the draw whose views are being resolved (nil for
 * compute): sampling that same texture while it is the pass's attachment
 * (a read-only DSV with an SRV of the same resource) keeps the copy. */
static X2MetalResource *g_draw_depth;
static id<MTLTexture> depth_texture_for_view(X2MetalResource *r, uint32_t format)
{
    uint32_t source=r.desc.format;
    BOOL valid=(source==39 && format==41) || (source==53 && format==56) ||
               (source==19 && (format==21 || format==22)) || (source==44 && (format==46 || format==47));
    if (!valid) { failed("incompatible depth resource shader view"); return nil; }
    if (r.desc.samples!=1) { failed("multisampled depth shader views require a per-sample transfer path"); return nil; }
    /* A depth-plane view samples the depth texture itself: Metal reads the
     * depth of a depth (or depth-stencil) texture through texture2d<float>
     * as R.  Copying the plane into a color texture cost two blits of the
     * whole depth buffer per write and split the frame into extra passes
     * (a half-resolution depth reduction measured 1.3 ms of GPU time with
     * the copies).  X2_DEPTH_VIEW_COPY=1 keeps the copy for comparison. */
    X2_ENV_ONCE(copy_env, "X2_DEPTH_VIEW_COPY");
    BOOL stencil_view=format==22 || format==47;
    if (!stencil_view && r!=g_draw_depth && !(copy_env && copy_env[0]=='1')) return r.texture;
    if (!r.depthViews) r.depthViews=[NSMutableDictionary dictionary];
    NSArray *cached=r.depthViews[@(format)];
    if (cached && [cached[0] unsignedLongLongValue]==r.contentVersion) return cached[1];
    /* An ordinary D3D texture instruction reads (R,0,0,1) for depth, or
     * (0,G,0,1) for a stencil view. Materialize the exact plane in a typed
     * color texture so its MSL texture declaration remains correct. The
     * planes are copied on the GPU in command order: a CPU round trip per
     * depth write stalled every frame. D24 depth is stored as float32 values
     * already quantized by shaders, clears and uploads, so the depth plane
     * equals the former decode of the packed readback. */
    x2_gpu_desc desc=r.desc; desc.bind=8; desc.format=(format==21 || format==46)?41:(format==22 || format==47)?62:format;
    id<MTLTexture> sampled=cached?cached[1]:make_texture(&desc,desc.format);
    if (!sampled) { failed("depth shader view texture allocation failed"); return nil; }
    BOOL stencil=format==22 || format==47;
    MTLBlitOption option=has_stencil(r.texture)?(stencil?MTLBlitOptionStencilFromDepthStencil:MTLBlitOptionDepthFromDepthStencil):MTLBlitOptionNone;
    NSUInteger unit=pixel_bytes(desc.format);
    id<MTLBlitCommandEncoder> blit=blit_encoder_for(r,nil); if (!blit) return nil;
    for (uint32_t sub=0;sub<desc.mips*desc.array;sub++) {
        NSUInteger mip,slice; subresource(r,sub,&mip,&slice); MTLSize size=size_of(r,mip);
        NSUInteger pitch=(size.width*unit+255)&~(NSUInteger)255, image=pitch*size.height;
        id<MTLBuffer> plane=[g_device newBufferWithLength:image*size.depth options:MTLResourceStorageModePrivate];
        if (!plane) { [blit endEncoding]; failed("depth view plane allocation failed"); return nil; }
        g_open_staging += plane.length;
        live_read(r.texture); [blit copyFromTexture:r.texture sourceSlice:slice sourceLevel:mip sourceOrigin:MTLOriginMake(0,0,0) sourceSize:size
                     toBuffer:plane destinationOffset:0 destinationBytesPerRow:pitch destinationBytesPerImage:image options:option];
        [blit copyFromBuffer:plane sourceOffset:0 sourceBytesPerRow:pitch sourceBytesPerImage:image sourceSize:size
                   toTexture:sampled destinationSlice:slice destinationLevel:mip destinationOrigin:MTLOriginMake(0,0,0)];
    }
    [blit endEncoding];
    r.depthViews[@(format)]=@[@(r.contentVersion),sampled];
    return sampled;
}
static int bc_decode_upload(X2MetalResource *r, id<MTLTexture> texture, uint32_t mode, uint32_t sub,
                            MTLOrigin origin, MTLSize size)
{
    if (!size.width || !size.height || !size.depth) return 1;
    NSMutableData *blocks=bc_blocks(r,sub); if (!blocks) return 0;
    MTLSize full=size_of(r,sub%r.desc.mips);
    NSUInteger rawRow=((full.width+3)/4)*x2_bc_block_bytes(mode), rawImage=rawRow*((full.height+3)/4);
    const uint8_t *source=(const uint8_t *)blocks.bytes+origin.z*rawImage+(origin.y/4)*rawRow+(origin.x/4)*x2_bc_block_bytes(mode);
    NSUInteger pitch=(size.width*x2_bc_pixel_bytes(mode)+255)&~(NSUInteger)255, image=pitch*size.height;
    id<MTLBuffer> staging=[g_device newBufferWithLength:image*size.depth options:MTLResourceStorageModeShared];
    if (!staging) return failed("BC decode staging allocation failed");
    if (!x2_bc_decode(mode,(uint32_t)size.width,(uint32_t)size.height,(uint32_t)size.depth,
                      source,rawRow,rawImage,staging.contents,pitch,image)) return failed("BC decode failed");
    return upload_staging(texture,sub%r.desc.mips,sub/r.desc.mips,origin,size,staging,pitch,image);
}
static id<MTLTexture> texture_for_view(X2MetalResource *r, uint32_t format)
{
    if (is_depth(r.texture)) return depth_texture_for_view(r,format);
    if (!r.bcFallback) return r.texture;
    if (x2_bc_family(format)!=x2_bc_family(r.desc.format)) { failed("BC view has an incompatible format family"); return nil; }
    NSNumber *mode=@(x2_bc_mode(format)); id<MTLTexture> texture=r.bcTextures[mode];
    if (!texture) {
        /* Storage is linear. sRGB views of RGBA8 perform conversion in the
         * sampling unit, after block decode and before texture filtering. */
        x2_gpu_desc desc=r.desc;
        texture=make_texture(&desc,x2_bc_decoded_format(mode.unsignedIntValue));
        if (!texture) { failed("decoded BC texture allocation failed"); return nil; }
        for (NSUInteger sub=0;sub<r.bcBlocks.count;sub++) if (r.bcBlocks[sub]!=NSNull.null) {
            if (!bc_decode_upload(r,texture,mode.unsignedIntValue,(uint32_t)sub,MTLOriginMake(0,0,0),size_of(r,sub%r.desc.mips))) return nil;
        }
        r.bcTextures[mode]=texture;
        r.bcGpuBytes+=texture.allocatedSize; atomic_fetch_add(&g_bc_gpu_bytes,texture.allocatedSize);
    }
    return texture;
}
/* Versions have their own lock, not the backend lock: deferred contexts map
 * dynamic buffers on game threads while the immediate context replays draws
 * under the backend lock, and waiting for a draw on every Map showed up as
 * the game threads' main mutex wait.  The functions below up to upload() run
 * under it.  Only the immediate context's thread switches a buffer's
 * current memory (use_version, upload), which is also the thread that draws. */
static os_unfair_lock g_version_lock=OS_UNFAIR_LOCK_INIT;
static void unlock_versions(int *unused) { (void)unused; os_unfair_lock_unlock(&g_version_lock); }
#define VERSION_LOCK os_unfair_lock_lock(&g_version_lock); int version_lock_ __attribute__((cleanup(unlock_versions)))=0; (void)version_lock_
static uint64_t resource_uid(X2MetalResource *r)
{
    static uint64_t last;                     /* under the version lock */
    if (!r->uid) r->uid=++last;
    return r->uid;
}
/* The CPU address of a buffer's current memory. */
static inline uint8_t *buffer_bytes(X2MetalResource *r)
{
    if (!r->bytes) r->bytes=(uint8_t *)r.buffer.contents;
    return r->bytes;
}
/* Spares are kept in the order they were replaced, which is the order the GPU
 * finishes them: when the oldest is still in use, so are the others. */
static void push_spare(X2MetalResource *r, X2MetalVersion *v)
{
    v->next=nil;
    if (r->spareHead) r->spareTail->next=v; else r->spareHead=v;
    r->spareTail=v;
}
static void unlink_spare(X2MetalResource *r, X2MetalVersion *before, X2MetalVersion *v)
{
    if (before) before->next=v->next; else r->spareHead=v->next;
    if (r->spareTail==v) r->spareTail=before;
    v->next=nil;
}
/* The buffer's current memory moves to the spares, tagged with its last use. */
static void retire_current(X2MetalResource *r)
{
    X2MetalVersion *old=r.version;
    if (!old) { old=[X2MetalVersion new]; old.buffer=r.buffer; old.owner=r; old->ownerId=resource_uid(r); old->bytes=buffer_bytes(r); }
    old.serial=r.useSerial; old.state=X2_VERSION_SPARE;
    push_spare(r,old);
}
/* ---- Constant chunks (use_constants in x2_gpu.h) ----
 * Recording threads write constant data into chunks; at replay a buffer only
 * points at its range, and consecutive draws bind the same MTLBuffer with
 * another offset.  A chunk is used again when no context or list holds it, no
 * buffer's contents are in it and the GPU finished the last draw that read
 * it.  A buffer that stops changing would keep its chunk: trim_chunks moves
 * such contents to the buffer's own memory. */
enum { CHUNK_BYTES=256*1024, CHUNK_KEEP_FRAMES=120, CHUNK_IDLE_FRAMES=1200 };
typedef struct x2_chunk {
    x2_gpu_chunk pub;                                /* first: the handle */
    const void *buffer;                              /* retained id<MTLBuffer> */
    int holds;
    _Atomic uint64_t serial;                         /* last command buffer that reads it */
    uint64_t frame;                                  /* when it was handed out */
    __unsafe_unretained X2MetalResource *first;      /* buffers whose contents are in it */
    struct x2_chunk *next;
} x2_chunk;
static os_unfair_lock g_chunk_lock=OS_UNFAIR_LOCK_INIT;
static x2_chunk *g_chunks; static unsigned g_chunk_count; static uint64_t g_chunk_frame, g_chunk_moves;
static void unlink_chunk(X2MetalResource *r)         /* under g_chunk_lock */
{
    x2_chunk *k=r->chunk; if (!k) return;
    if (r->chunkPrev) r->chunkPrev->chunkNext=r->chunkNext; else k->first=r->chunkNext;
    if (r->chunkNext) r->chunkNext->chunkPrev=r->chunkPrev;
    r->chunk=NULL; r->chunkNext=r->chunkPrev=nil;
}
static void drop_chunk(X2MetalResource *r)           /* the contents are replaced or no longer needed */
{
    os_unfair_lock_lock(&g_chunk_lock); unlink_chunk(r); os_unfair_lock_unlock(&g_chunk_lock);
}
static x2_gpu_chunk *take_chunk(void)
{
    os_unfair_lock_lock(&g_chunk_lock);
    x2_chunk *k=g_chunks;
    while (k && (k->holds || k->first || pending(atomic_load_explicit(&k->serial,memory_order_relaxed)))) k=k->next;
    if (k) { k->holds=1; k->frame=g_chunk_frame; }
    os_unfair_lock_unlock(&g_chunk_lock);
    if (k) return &k->pub;
    /* Only the CPU writes chunks, and never while the GPU may read them. */
    id<MTLBuffer> buffer=[g_device newBufferWithLength:CHUNK_BYTES options:MTLResourceStorageModeShared|MTLResourceHazardTrackingModeUntracked];
    k=buffer?calloc(1,sizeof *k):NULL;
    if (!k) { failed("constant chunk allocation failed"); return NULL; }
    k->pub.bytes=(uint8_t *)buffer.contents; k->pub.size=CHUNK_BYTES;
    k->buffer=CFBridgingRetain(buffer); k->holds=1;
    mem_add(X2_MEM_CB_VERSION,CHUNK_BYTES,1);
    os_unfair_lock_lock(&g_chunk_lock);
    k->frame=g_chunk_frame; g_chunk_count++;
    x2_chunk **at=&g_chunks; while (*at) at=&(*at)->next;      /* last: the first ones stay in use, the rest age */
    *at=k;
    os_unfair_lock_unlock(&g_chunk_lock);
    return &k->pub;
}
static void hold_chunk(x2_gpu_chunk *chunk, int delta)
{
    os_unfair_lock_lock(&g_chunk_lock); ((x2_chunk *)chunk)->holds+=delta; os_unfair_lock_unlock(&g_chunk_lock);
}
/* A shader may declare more than the D3D size (grow_constants): the range then
 * covers the grown size, unless that would mostly be zeros. */
static uint32_t constant_span(void *resource)
{
    X2MetalResource *r=(__bridge X2MetalResource *)resource;
    NSUInteger span=r.storageLength;
    return span<=2*(NSUInteger)r.desc.width+256 && span<=CHUNK_BYTES/4 ? (uint32_t)span : 0;
}
static void use_constants(const x2_gpu_constants *c, uint32_t n)
{
    os_unfair_lock_lock(&g_chunk_lock);
    for (uint32_t i=0;i<n;i++) {
        __unsafe_unretained X2MetalResource *r=(__bridge X2MetalResource *)c[i].resource;
        x2_chunk *k=(x2_chunk *)c[i].chunk;
        if (r->chunk!=k) {
            unlink_chunk(r);
            r->chunkNext=k->first; if (k->first) k->first->chunkPrev=r;
            k->first=r; r->chunk=k;
        }
        r->chunkOffset=c[i].offset; r->chunkLength=c[i].length;
    }
    os_unfair_lock_unlock(&g_chunk_lock);
}
static X2MetalVersion *take_spare(X2MetalResource *r)
{
    X2MetalVersion *before=nil, *v=r->spareHead;
    while (v) {
        if (v.holds) { before=v; v=v->next; continue; }
        if (pending(v.serial)) return nil;
        unlink_spare(r,before,v);
        if (v.buffer.length>=r.storageLength) { v.state=X2_VERSION_OUT; return v; }
        /* Shorter than the storage grow_constants set: drop it (command
         * buffers still using it retain the MTLBuffer).  The wrapper of the
         * original buffer carries no bytes of its own. */
        if (!v.memBytes && r.memBytes) { mem_add(r.memKind,-(int64_t)r.memBytes,0); r.memBytes=0; }
        v=before?before->next:r->spareHead;
    }
    return nil;
}
static X2MetalVersion *new_version(X2MetalResource *r)
{
    X2MetalVersion *v=take_spare(r);
    if (v) return v;
    v=[X2MetalVersion new];
    /* New Metal buffers are zero-filled, so bytes past the D3D size stay zero. */
    v.buffer=[g_device newBufferWithLength:r.storageLength options:MTLResourceStorageModeShared];
    if (!v.buffer) { failed("Metal buffer version allocation failed"); return nil; }
    v.owner=r; v->ownerId=resource_uid(r); v->bytes=(uint8_t *)v.buffer.contents; v.state=X2_VERSION_OUT;
    v.memKind=(r.desc.bind&4)?X2_MEM_CB_VERSION:X2_MEM_VERSION; v.memBytes=v.buffer.allocatedSize;
    mem_add(v.memKind,(int64_t)v.memBytes,1);
    return v;
}
static void make_current(X2MetalResource *r, X2MetalVersion *v)
{
    retire_current(r);
    v.state=X2_VERSION_CURRENT;
    r.version=v; r.buffer=v.buffer; r->bufferLength=r->_buffer.length; r->bytes=v->bytes; r.useSerial=r.writeSerial=0;
    /* Cached texture-buffer views reference the old storage. */
    r.bufferTextures=nil; r->bufTexture=nil;
}
/* Moves contents that are in a chunk to the buffer's own memory, for the
 * paths that read or write a buffer as a whole.  Drawing thread. */
static int own_memory(X2MetalResource *r)
{
    x2_chunk *k=r->chunk; if (!k) return 1;
    if (pending(r.useSerial) || r.buffer.length<r.storageLength) {
        VERSION_LOCK;
        X2MetalVersion *v=new_version(r);
        if (!v) return 0;
        make_current(r,v);
    }
    memcpy(buffer_bytes(r),k->pub.bytes+r->chunkOffset,r.desc.width);
    drop_chunk(r);
    return 1;
}
/* Once per frame on the drawing thread: buffers whose contents have been in a
 * chunk for long get their own memory back, and chunks left over from a
 * heavier scene are freed. */
static void trim_chunks(void)
{
    X2MetalResource *move[64]; unsigned n=0;
    x2_chunk *idle=NULL;
    os_unfair_lock_lock(&g_chunk_lock);
    g_chunk_frame++;
    for (x2_chunk **at=&g_chunks, *k; (k=*at); at=&k->next) {
        if (k->holds) continue;
        if (k->first) {
            /* Linked buffers are alive: destroy_resource unlinks before it releases. */
            if (g_chunk_frame-k->frame>CHUNK_KEEP_FRAMES)
                for (__unsafe_unretained X2MetalResource *r=k->first;r && n<64;r=r->chunkNext) move[n++]=r;
        } else if (!idle && g_chunk_frame-k->frame>CHUNK_IDLE_FRAMES && !pending(atomic_load_explicit(&k->serial,memory_order_relaxed))) {
            idle=k; *at=k->next; g_chunk_count--;
            if (!*at) break;
        }
    }
    os_unfair_lock_unlock(&g_chunk_lock);
    for (unsigned i=0;i<n;i++) if (own_memory(move[i])) g_chunk_moves++;
    if (idle) { CFRelease(idle->buffer); free(idle); mem_add(X2_MEM_CB_VERSION,-CHUNK_BYTES,-1); }
}
/* A shader declares more constants than the bound buffer holds: D3D11 reads
 * the rest as zero, Metal does not bound-check.  Grow the buffer's storage to
 * the declaration (versions made from now on use it too) and make a grown
 * copy current; new Metal buffers are zero-filled.  Runs on the drawing
 * thread, the one that switches current memory; draws wait for completion,
 * so the shared contents are current. */
static id<MTLBuffer> grow_constants(X2MetalResource *r, NSUInteger need)
{
    NSUInteger length=(need+255)&~(NSUInteger)255;
    if (r.storageLength<length) r.storageLength=length;
    if (r->chunk) return own_memory(r)?r.buffer:nil;
    VERSION_LOCK;
    X2MetalVersion *v=new_version(r);
    if (!v) return nil;
    memcpy(v->bytes,buffer_bytes(r),r.desc.width);
    v.state=X2_VERSION_OUT;
    make_current(r,v);
    return r.buffer;
}
static void *buffer_version(void *handle, void **contents)
{
    VERSION_LOCK;
    X2MetalResource *r=(__bridge X2MetalResource *)handle;
    if (!r.buffer) { failed("buffer version of a texture"); return NULL; }
    X2MetalVersion *v=new_version(r);
    if (!v) return NULL;
    v.holds=1;
    *contents=v->bytes;
    return (void *)CFBridgingRetain(v);
}
static int use_version(void *handle, void *version)
{
    VERSION_LOCK;
    X2MetalResource *r=(__bridge X2MetalResource *)handle;
    X2MetalVersion *v=(__bridge X2MetalVersion *)version;
    if (v->ownerId!=r->uid) return failed("buffer version belongs to another buffer");
    if (r.version==v) return 1;
    if (v.state==X2_VERSION_SPARE) {
        X2MetalVersion *before=nil;
        for (X2MetalVersion *k=r->spareHead;k && k!=v;k=k->next) before=k;
        unlink_spare(r,before,v);
    }
    make_current(r,v);
    return 1;
}
static void *version_contents(void *handle, void *version)
{
    VERSION_LOCK;
    X2MetalResource *r=(__bridge X2MetalResource *)handle;
    if (!version) return buffer_bytes(r);
    X2MetalVersion *v=(__bridge X2MetalVersion *)version;
    return v->ownerId==r->uid ? v->bytes : NULL;
}
static void hold_version(void *version, int delta)
{
    VERSION_LOCK;
    if (delta>0) { ((__bridge X2MetalVersion *)version).holds++; CFRetain(version); return; }
    X2MetalVersion *v=CFBridgingRelease(version);
    if (--v.holds) return;
    if (v.state!=X2_VERSION_OUT) return;
    /* Never used: it becomes the next spare to take. */
    X2MetalResource *r=v.owner;
    if (r) {
        v.serial=0; v.state=X2_VERSION_SPARE;
        v->next=r->spareHead; r->spareHead=v;
        if (!r->spareTail) r->spareTail=v;
    }
}

static int upload(void *handle, uint32_t sub, const x2_gpu_box *box, const void *bytes, uint32_t row, uint32_t depth)
{
    BACKEND_LOCK;
    @autoreleasepool {
        X2MetalResource *r = (__bridge X2MetalResource *)handle;
        if (!bytes) return failed("null upload source");
        if (r.buffer) {
            uint32_t left = box ? box->left : 0, right = box ? box->right : r.desc.width;
            if (right > r.desc.width || left > right) return failed("buffer upload out of range");
            if (r->chunk) {
                if (left || right<r.desc.width) { if (!own_memory(r)) return 0; }
                else drop_chunk(r);
            }
            if (pending(r.useSerial)) {
                /* Earlier commands still read this buffer. Rename it so they
                 * keep the old contents (as DXMT does for discarding maps).
                 * Spares come from the same resource, so bytes past the D3D
                 * size stay zero. */
                BOOL partial=left || right<r.desc.width;
                if (partial && pending(r.writeSerial) && !flush(YES, X2_SYNC_UPLOAD)) return 0;
                VERSION_LOCK;
                X2MetalVersion *fresh=new_version(r);
                if (!fresh) return 0;
                if (partial) memcpy(fresh->bytes,buffer_bytes(r),r.desc.width);
                make_current(r,fresh);
            }
            memcpy(buffer_bytes(r) + left, bytes, right - left); return 1;
        }
        MTLOrigin origin; MTLSize size;
        if (!texture_region(r,sub,box,&origin,&size)) return 0;
        if (!size.width || !size.height || !size.depth) return 1;
        NSUInteger mip, slice; subresource(r, sub, &mip, &slice);
        r.contentVersion++;
        unsigned bw = block_width(r.desc.format), unit = pixel_bytes(r.desc.format);
        NSUInteger rows = (size.height + bw-1)/bw, useful = (size.width + bw-1)/bw*unit;
        NSUInteger pitch = (useful+255)&~(NSUInteger)255, image = pitch*rows;
        if (row < useful || (size.depth > 1 && depth < row*rows)) return failed("texture upload pitch is too small");
        if (has_stencil(r.texture)) {
            for (NSUInteger plane=0;plane<2;plane++) {
                NSUInteger component=plane?1:4, planePitch=(size.width*component+255)&~(NSUInteger)255, planeImage=planePitch*size.height;
                id<MTLBuffer> staging=[g_device newBufferWithLength:planeImage*size.depth options:MTLResourceStorageModeShared];
                if (!staging) return failed("packed depth upload staging allocation failed");
                for (NSUInteger z=0;z<size.depth;z++) for (NSUInteger y=0;y<size.height;y++) for (NSUInteger x=0;x<size.width;x++) {
                    uint8_t *dest=(uint8_t *)staging.contents+z*planeImage+y*planePitch+x*component;
                    const uint8_t *source=(const uint8_t *)bytes+z*depth+y*row+x*unit;
                    if (is_depth24(r)) {
                        uint32_t packed; memcpy(&packed,source,4);
                        if (plane) *dest=(uint8_t)(packed>>24);
                        else { float value=x2_depth24_float(packed); memcpy(dest,&value,4); }
                    } else memcpy(dest,source+(plane?4:0),component);
                }
                if (!upload_plane(r.texture,mip,slice,origin,size,staging,planePitch,planeImage,
                                  plane?MTLBlitOptionStencilFromDepthStencil:MTLBlitOptionDepthFromDepthStencil)) return 0;
            }
            return 1;
        }
        if (r.bcFallback) {
            NSMutableData *blocks=bc_blocks(r,sub); if (!blocks) return 0;
            MTLSize full=size_of(r,mip); NSUInteger rawRow=((full.width+3)/4)*unit, rawImage=rawRow*((full.height+3)/4);
            for (NSUInteger z=0;z<size.depth;z++) for (NSUInteger y=0;y<rows;y++)
                memcpy((uint8_t *)blocks.mutableBytes+(z+origin.z)*rawImage+(y+origin.y/4)*rawRow+origin.x/4*unit,
                       (const uint8_t *)bytes+z*depth+y*row,useful);
            for (NSNumber *mode in r.bcTextures)
                if (!bc_decode_upload(r,r.bcTextures[mode],mode.unsignedIntValue,sub,origin,size)) return 0;
            return 1;
        }
        id<MTLBuffer> staging = [g_device newBufferWithLength:image*size.depth options:MTLResourceStorageModeShared];
        if (!staging) return failed("upload staging allocation failed");
        for (NSUInteger z = 0; z < size.depth; z++) for (NSUInteger y = 0; y < rows; y++)
            memcpy((uint8_t *)staging.contents+z*image+y*pitch, (const uint8_t *)bytes+z*depth+y*row, useful);
        if (!upload_staging(r.texture,mip,slice,origin,size,staging,pitch,image)) return 0;
        mark_texture_write(r);
        return 1;
    }
}
static int download_inner(void *handle, uint32_t sub, void *bytes, uint32_t row, uint32_t depth)
{
    @autoreleasepool {
        X2MetalResource *r = (__bridge X2MetalResource *)handle;
        if (!bytes) return failed("null download destination");
        if (r.buffer) {
            if (!own_memory(r)) return 0;
            if (pending(r.writeSerial) && !flush(YES, X2_SYNC_READBACK)) return 0;
            memcpy(bytes, r.buffer.contents, r.desc.width); return 1;
        }
        MTLOrigin origin; MTLSize checked;
        if (!texture_region(r,sub,NULL,&origin,&checked)) return 0;
        if (r.desc.samples!=1) return failed("multisample texture readback requires a per-sample transfer path");
        NSUInteger mip, slice; subresource(r, sub, &mip, &slice);
        MTLSize size = size_of(r, mip); unsigned bw = block_width(r.desc.format), unit = pixel_bytes(r.desc.format);
        NSUInteger rows = (size.height+bw-1)/bw, useful = (size.width+bw-1)/bw*unit;
        NSUInteger pitch = (useful+255)&~(NSUInteger)255, image = pitch*rows;
        if (row<useful || (size.depth>1 && depth<row*rows)) return failed("texture download pitch is too small");
        if (r.readbackBuffer) {
            if (!wait_for_readback_writer(r.writeSerial)) return 0;
            const uint8_t *source=r.readbackBuffer.contents;
            for (NSUInteger y=0;y<rows;y++)
                memcpy((uint8_t *)bytes+y*row,source+y*r.readbackPitch,useful);
            return 1;
        }
        if (has_stencil(r.texture)) {
            id<MTLBuffer> planes[2]={download_plane(r,sub,4,MTLBlitOptionDepthFromDepthStencil),
                                    download_plane(r,sub,1,MTLBlitOptionStencilFromDepthStencil)};
            if (!planes[0] || !planes[1]) return 0;
            NSUInteger pitches[2]={(size.width*4+255)&~(NSUInteger)255,(size.width+255)&~(NSUInteger)255};
            for (NSUInteger z=0;z<size.depth;z++) for (NSUInteger y=0;y<size.height;y++) for (NSUInteger x=0;x<size.width;x++) {
                uint8_t *dest=(uint8_t *)bytes+z*depth+y*row+x*unit;
                const uint8_t *source=(const uint8_t *)planes[0].contents+(z*size.height+y)*pitches[0]+x*4;
                uint8_t stencil=((const uint8_t *)planes[1].contents)[(z*size.height+y)*pitches[1]+x];
                if (is_depth24(r)) {
                    float value; memcpy(&value,source,4); uint32_t packed=x2_depth24_encode(value)|((uint32_t)stencil<<24);
                    memcpy(dest,&packed,4);
                } else {
                    memcpy(dest,source,4); dest[4]=stencil;
                    memset(dest+5,0,3); /* DXGI's unused X24 bits have no value semantics. */
                }
            }
            return 1;
        }
        if (r.bcFallback) {
            NSMutableData *blocks=bc_blocks(r,sub); if (!blocks) return 0;
            for (NSUInteger z=0;z<size.depth;z++) for (NSUInteger y=0;y<rows;y++)
                memcpy((uint8_t *)bytes+z*depth+y*row,(const uint8_t *)blocks.bytes+z*useful*rows+y*useful,useful);
            return 1;
        }
        id<MTLBuffer> staging = [g_device newBufferWithLength:image*size.depth options:MTLResourceStorageModeShared];
        if (!staging) return failed("readback staging allocation failed");
        id<MTLBlitCommandEncoder> blit = blit_encoder(); if (!blit) return 0;
        live_read(r.texture); [blit copyFromTexture:r.texture sourceSlice:slice sourceLevel:mip sourceOrigin:MTLOriginMake(0,0,0) sourceSize:size
                    toBuffer:staging destinationOffset:0 destinationBytesPerRow:pitch destinationBytesPerImage:image];
        g_open_staging += staging.length;
        [blit endEncoding]; if (!flush(YES, X2_SYNC_READBACK)) return 0;
        for (NSUInteger z = 0; z < size.depth; z++) for (NSUInteger y = 0; y < rows; y++)
            memcpy((uint8_t *)bytes+z*depth+y*row, (const uint8_t *)staging.contents+z*image+y*pitch, useful);
        return 1;
    }
}
static int download(void *handle, uint32_t sub, void *bytes, uint32_t row, uint32_t depth, enum x2_download_reason reason)
{
    BACKEND_LOCK;
    if (!g_readback_trace) return download_inner(handle, sub, bytes, row, depth);
    static const char *const reasons[X2_DOWNLOAD_COUNT] = {
        [X2_DOWNLOAD_MAP] = "map", [X2_DOWNLOAD_DEPTH_COPY] = "depth-copy",
        [X2_DOWNLOAD_BC_COPY] = "bc-copy", [X2_DOWNLOAD_PROBE] = "probe"
    };
    static uint64_t seen[X2_DOWNLOAD_COUNT], waits[X2_DOWNLOAD_COUNT];
    X2MetalResource *r = (__bridge X2MetalResource *)handle;
    uint64_t completed = atomic_load(&g_completed);
    uint64_t start = now_ns(), baseWait = g_submit_ns, baseCommits = g_submits;
    int ok = download_inner(handle, sub, bytes, row, depth);
    uint64_t elapsed = now_ns() - start, waited = g_submit_ns - baseWait;
    uint64_t index = ++seen[reason];
    waits[reason] += waited;
    if (index <= 8 || index % 120 == 0) {
        MTLSize size = r.buffer ? MTLSizeMake(r.desc.width,1,1) : size_of(r, sub % r.desc.mips);
        fprintf(stderr, "x2 readback: %s #%llu gpu=%p dxgi=%u metal=%lu sub=%u size=%lux%lux%lu "
                "row=%u slice=%u shared=%d writer=%llu completed=%llu age=%llu "
                "commits=%llu wait=%.3fms total=%.3fms avg-wait=%.3fms ok=%d\n",
                reasons[reason], (unsigned long long)index, handle, r.desc.format, (unsigned long)r.texture.pixelFormat,
                sub, (unsigned long)size.width, (unsigned long)size.height, (unsigned long)size.depth, row, depth,
                r.readbackBuffer!=nil, (unsigned long long)r.writeSerial, (unsigned long long)completed,
                (unsigned long long)(r.writeSerial ? g_readback_frame-r.readbackWriteFrame : 0),
                (unsigned long long)(g_submits - baseCommits), waited / 1e6, elapsed / 1e6,
                waits[reason] / (1e6 * index), ok);
    }
    return ok;
}
static void fi_note_copy(__unsafe_unretained X2MetalResource *dst, __unsafe_unretained X2MetalResource *src, BOOL whole);
static int copy_resource(void *dh, uint32_t ds, uint32_t x, uint32_t y, uint32_t z, void *sh, uint32_t ss, const x2_gpu_box *box)
{
    BACKEND_LOCK;
    @autoreleasepool {
        X2MetalResource *dst = (__bridge X2MetalResource *)dh, *src = (__bridge X2MetalResource *)sh;
        if (is_depth(src.texture) || is_depth(dst.texture)) {
            if (src.desc.samples!=1 || dst.desc.samples!=1) return failed("multisample depth copy is not implemented");
            MTLOrigin origin; MTLSize size;
            if (!texture_region(src,ss,box,&origin,&size)) return 0;
            if (!size.width || !size.height || !size.depth) return 1;
            if (src.texture.pixelFormat==dst.texture.pixelFormat) {
                /* Same physical depth/stencil format: an ordered GPU blit. The
                 * CPU round trip below stalled the frame on every copy. */
                if (size.width>UINT32_MAX-x || size.height>UINT32_MAX-y || size.depth>UINT32_MAX-z) return failed("depth copy offset overflow");
                x2_gpu_box target={x,y,z,x+(uint32_t)size.width,y+(uint32_t)size.height,z+(uint32_t)size.depth};
                MTLOrigin targetOrigin; MTLSize targetSize;
                if (!texture_region(dst,ds,&target,&targetOrigin,&targetSize)) return 0;
                NSUInteger sm,sl,dm,dl; subresource(src,ss,&sm,&sl); subresource(dst,ds,&dm,&dl);
                id<MTLBlitCommandEncoder> blit=blit_encoder_for(src,dst); if (!blit) return 0;
                live_read(src.texture); [blit copyFromTexture:src.texture sourceSlice:sl sourceLevel:sm sourceOrigin:origin sourceSize:size
                            toTexture:dst.texture destinationSlice:dl destinationLevel:dm destinationOrigin:MTLOriginMake(x,y,z)];
                [blit endEncoding];
                dst.contentVersion++;
                return 1;
            }
            if (!size.width || !size.height || !size.depth) return 1;
            if (pixel_bytes(src.desc.format)!=pixel_bytes(dst.desc.format)) return failed("depth copy pixel sizes differ");
            if (size.width>UINT32_MAX-x || size.height>UINT32_MAX-y || size.depth>UINT32_MAX-z) return failed("depth copy offset overflow");
            MTLSize full=size_of(src,ss%src.desc.mips); NSUInteger unit=pixel_bytes(src.desc.format), row=full.width*unit,image=row*full.height;
            NSMutableData *raw=[NSMutableData dataWithLength:image*full.depth];
            if (!download(sh,ss,raw.mutableBytes,(uint32_t)row,(uint32_t)image,X2_DOWNLOAD_DEPTH_COPY)) return 0;
            x2_gpu_box target={x,y,z,x+(uint32_t)size.width,y+(uint32_t)size.height,z+(uint32_t)size.depth};
            return upload(dh,ds,&target,(const uint8_t *)raw.bytes+origin.z*image+origin.y*row+origin.x*unit,(uint32_t)row,(uint32_t)image);
        }
        if (dst.bcFallback || src.bcFallback) {
            if (x2_bc_family(src.desc.format)!=x2_bc_family(dst.desc.format)) return failed("BC copy has incompatible format families");
            MTLOrigin origin; MTLSize size;
            if (!texture_region(src,ss,box,&origin,&size)) return 0;
            if (!size.width || !size.height || !size.depth) return 1;
            if (size.width>UINT32_MAX-x || size.height>UINT32_MAX-y || size.depth>UINT32_MAX-z) return failed("BC copy offset overflow");
            x2_gpu_box target={x,y,z,x+(uint32_t)size.width,y+(uint32_t)size.height,z+(uint32_t)size.depth};
            MTLOrigin targetOrigin; MTLSize targetSize;
            if (!texture_region(dst,ds,&target,&targetOrigin,&targetSize)) return 0;
            MTLSize full=size_of(src,ss%src.desc.mips);
            NSUInteger unit=x2_bc_block_bytes(src.desc.format), row=((full.width+3)/4)*unit, image=row*((full.height+3)/4);
            NSMutableData *blocks=src.bcFallback?bc_blocks(src,ss):[NSMutableData dataWithLength:image*full.depth];
            if (!blocks || (!src.bcFallback && !download(sh,ss,blocks.mutableBytes,(uint32_t)row,(uint32_t)image,X2_DOWNLOAD_BC_COPY))) return 0;
            return upload(dh,ds,&target,(const uint8_t *)blocks.bytes+origin.z*image+origin.y/4*row+origin.x/4*unit,
                          (uint32_t)row,(uint32_t)image);
        }
        if (dst.buffer && src.buffer) {
            NSUInteger left = box ? box->left : 0, right = box ? box->right : src.desc.width;
            if (left > right || right > src.desc.width || x > dst.desc.width || right-left > dst.desc.width-x)
                return failed("buffer copy out of range");
            if (!own_memory(src) || !own_memory(dst)) return 0;
            id<MTLBlitCommandEncoder> blit = blit_encoder_for(nil,nil); if (!blit) return 0;
            [blit copyFromBuffer:src.buffer sourceOffset:left toBuffer:dst.buffer destinationOffset:x size:right-left];
            [blit endEncoding]; src.useSerial=dst.useSerial=dst.writeSerial=g_serial; return 1;
        } else if (dst.texture && src.texture) {
            id<MTLBlitCommandEncoder> blit = blit_encoder_for(src,dst); if (!blit) return 0;
            NSUInteger sm, sl, dm, dl; subresource(src, ss, &sm, &sl); subresource(dst, ds, &dm, &dl);
            MTLSize size = box ? MTLSizeMake(box->right-box->left, box->bottom-box->top, box->back-box->front) : size_of(src,sm);
            MTLOrigin origin = MTLOriginMake(box ? box->left : 0, box ? box->top : 0, box ? box->front : 0);
            live_read(src.texture); [blit copyFromTexture:src.texture sourceSlice:sl sourceLevel:sm sourceOrigin:origin sourceSize:size
                       toTexture:dst.texture destinationSlice:dl destinationLevel:dm destinationOrigin:MTLOriginMake(x,y,z)];
            [blit endEncoding]; dst.contentVersion++; mark_texture_write(dst);
            fi_note_copy(dst,src,!ss && !ds && !x && !y && !origin.x && !origin.y && size.width==src.texture.width && size.height==src.texture.height &&
                                 size.width==dst.texture.width && size.height==dst.texture.height);
            return 1;
        } else return failed("cannot copy a buffer to a texture with CopyResource");
    }
}
static id<MTLTexture> color_texture_for_view(X2MetalResource *r, uint32_t format)
{
    MTLPixelFormat pixel=pixel_format(format);
    if (!r.texture || is_depth(r.texture) || pixel==MTLPixelFormatInvalid) { failed("invalid color render target view"); return nil; }
    if (pixel==r.texture.pixelFormat) return r.texture;
    NSNumber *key=@(pixel);
    id<MTLTexture> view=r.rtvViews[key];
    if (view) return view;
    view_format_check(r.texture,pixel,"rtv");
    view=[r.texture newTextureViewWithPixelFormat:pixel];
    if (!view) { failed("Metal render target view format is incompatible"); return nil; }
    if (!r.rtvViews) r.rtvViews=[NSMutableDictionary dictionary];
    r.rtvViews[key]=view;
    return view;
}
static int clear_color(void *handle, uint32_t sub, uint32_t format, const float color[4])
{
    BACKEND_LOCK;
    @autoreleasepool {
        X2MetalResource *r = (__bridge X2MetalResource *)handle;
        id<MTLTexture> target=color_texture_for_view(r,format); if (!target) return 0;
        NSUInteger mip, slice; subresource(r,sub,&mip,&slice);
        X2PendingClear *c=[X2PendingClear new];
        c.resource=r; c.texture=target; c.level=mip; c.slice=slice;
        c.color=MTLClearColorMake(color[0],color[1],color[2],color[3]);
        return clear_now_or_later(c);
    }
}
static int clear_depth(void *handle, uint32_t sub, uint32_t flags, float depth, uint8_t stencil)
{
    BACKEND_LOCK;
    @autoreleasepool {
        X2MetalResource *r=(__bridge X2MetalResource *)handle;
        if (!is_depth(r.texture) || (flags&~3u)) return failed("invalid depth/stencil clear");
        if (!(flags&1) && (!(flags&2) || !has_stencil(r.texture))) return 1;
        MTLOrigin origin; MTLSize size;
        if (!texture_region(r,sub,NULL,&origin,&size)) return 0;
        NSUInteger mip,slice; subresource(r,sub,&mip,&slice);
        if (!(depth>=0)) depth=0; if (depth>1) depth=1;
        if (is_depth24(r)) depth=x2_depth24_float(x2_depth24_encode(depth));
        X2PendingClear *c=[X2PendingClear new];
        c.resource=r; c.texture=r.texture; c.level=mip; c.slice=slice; c.depth=YES;
        c.flags=flags&(has_stencil(r.texture)?3u:1u); c.depthValue=depth; c.stencil=stencil;
        r.contentVersion++;
        return clear_now_or_later(c);
    }
}
static id<MTLLibrary> builtin_library(void)
{
    static id<MTLLibrary> library;
    if (!library) {
        NSURL *url=[[NSBundle mainBundle] URLForResource:@"x2_builtin" withExtension:@"metallib" subdirectory:@"shaders"];
        NSError *error=nil;
        if (url) library=[g_device newLibraryWithURL:url error:&error];
        if (!library) failed(error.localizedDescription.UTF8String ?: "offline Metal support library is missing");
    }
    return library;
}
static id<MTLRenderPipelineState> present_pipeline(void)
{
    if (g_present_pipeline) return g_present_pipeline;
    id<MTLLibrary> library=builtin_library();
    if (!library) return nil;
    NSError *error=nil;
    MTLRenderPipelineDescriptor *pipeline=[MTLRenderPipelineDescriptor new];
    pipeline.vertexFunction=[library newFunctionWithName:@"x2_present_vs"];
    pipeline.fragmentFunction=[library newFunctionWithName:@"x2_present_ps"];
    if (!pipeline.vertexFunction || !pipeline.fragmentFunction) { failed("offline presentation entry is missing"); return nil; }
    pipeline.colorAttachments[0].pixelFormat=MTLPixelFormatBGRA8Unorm;
    g_present_pipeline=[g_device newRenderPipelineStateWithDescriptor:pipeline error:&error];
    if (!g_present_pipeline) failed(error.localizedDescription.UTF8String ?: "presentation pipeline could not compile");
    return g_present_pipeline;
}
/* Copies (or, for a different format, draws) a finished frame into a drawable. */
static BOOL write_presented(id<MTLCommandBuffer> cmd, id<MTLTexture> texture, id<MTLTexture> target)
{
    MTLPixelFormat format=texture.pixelFormat;
    if (format==g_layer.pixelFormat) {
        id<MTLBlitCommandEncoder> blit = [cmd blitCommandEncoder];
        if (!blit) return failed("could not allocate Metal blit encoder");
        live_read(texture); [blit copyFromTexture:texture sourceSlice:0 sourceLevel:0 sourceOrigin:MTLOriginMake(0,0,0)
              sourceSize:MTLSizeMake(texture.width,texture.height,1) toTexture:target
        destinationSlice:0 destinationLevel:0 destinationOrigin:MTLOriginMake(0,0,0)];
        [blit endEncoding];
        return YES;
    }
    id<MTLTexture> source=texture;
    /* Present scans out stored values. Avoid an sRGB decode while
     * reading a gamma-encoded backbuffer into the linear UNORM layer. */
    MTLPixelFormat linear=format==MTLPixelFormatBGRA8Unorm_sRGB?MTLPixelFormatBGRA8Unorm:
        format==MTLPixelFormatRGBA8Unorm_sRGB?MTLPixelFormatRGBA8Unorm:format;
    if (linear!=format) { view_format_check(source,linear,"present"); source=[source newTextureViewWithPixelFormat:linear]; }
    if (!source) return failed("presentation linear texture view could not be created");
    id<MTLRenderPipelineState> pipeline=present_pipeline(); if (!pipeline) return NO;
    MTLRenderPassDescriptor *pass=[MTLRenderPassDescriptor renderPassDescriptor];
    pass.colorAttachments[0].texture=target;
    pass.colorAttachments[0].loadAction=MTLLoadActionDontCare;
    pass.colorAttachments[0].storeAction=MTLStoreActionStore;
    id<MTLRenderCommandEncoder> encoder=[cmd renderCommandEncoderWithDescriptor:pass];
    if (!encoder) return failed("presentation render encoder could not be created");
    [encoder setRenderPipelineState:pipeline]; live_read(source); [encoder setFragmentTexture:source atIndex:0];
    [encoder setViewport:(MTLViewport){0,0,(double)source.width,(double)source.height,0,1}];
    [encoder drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:3];
    [encoder endEncoding];
    return YES;
}

/* The last step to the screen, for every image: x2_show_ps with the notice's tile (host/ios/x2_notice.m). */
extern uint8_t *x2_notice_tile(uint32_t *w, uint32_t *h, float *scale);   /* RG8, malloc'ed; scale: pixels per point */
static double g_screen_w, g_screen_h;      /* pixels, landscape; the shell sets them */
static BOOL show_picture(id<MTLCommandBuffer> cmd, id<MTLTexture> image, id<MTLTexture> target)
{
    static id<MTLRenderPipelineState> pipeline;
    static id<MTLTexture> notice;
    static float scale;
    if (!pipeline) {
        id<MTLLibrary> library=builtin_library(); if (!library) return NO;
        MTLRenderPipelineDescriptor *d=[MTLRenderPipelineDescriptor new];
        d.vertexFunction=[library newFunctionWithName:@"x2_present_vs"];
        d.fragmentFunction=[library newFunctionWithName:@"x2_show_ps"];
        d.colorAttachments[0].pixelFormat=target.pixelFormat;
        NSError *error=nil;
        if (d.vertexFunction && d.fragmentFunction) pipeline=[g_device newRenderPipelineStateWithDescriptor:d error:&error];
        if (!pipeline) return failed(error.localizedDescription.UTF8String ?: "offline presentation entry is missing");
    }
    if (!notice) {
        uint32_t w=0, h=0; uint8_t *pixels=x2_notice_tile(&w,&h,&scale);
        if (!pixels) return failed("the notice could not be drawn");
        MTLTextureDescriptor *d=[MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatRG8Unorm width:w height:h mipmapped:YES];
        d.storageMode=MTLStorageModeShared; d.usage=MTLTextureUsageShaderRead;
        id<MTLTexture> t=[g_device newTextureWithDescriptor:d];
        [t replaceRegion:MTLRegionMake2D(0,0,w,h) mipmapLevel:0 withBytes:pixels bytesPerRow:2*w];
        free(pixels);
        id<MTLBlitCommandEncoder> blit=t?[cmd blitCommandEncoder]:nil;
        if (!blit) return failed("the notice texture could not be created");
        [blit generateMipmapsForTexture:t]; [blit endEncoding];
        notice=t;
    }
    MTLRenderPassDescriptor *pass=[MTLRenderPassDescriptor renderPassDescriptor];
    pass.colorAttachments[0].texture=target;
    pass.colorAttachments[0].loadAction=MTLLoadActionDontCare;
    pass.colorAttachments[0].storeAction=MTLStoreActionStore;
    id<MTLRenderCommandEncoder> encoder=[cmd renderCommandEncoderWithDescriptor:pass];
    if (!encoder) return failed("presentation render encoder could not be created");
    /* the size the image has on screen, so that the text is as large at any render size */
    double fit=g_screen_w>0 ? MIN(g_screen_w/image.width,g_screen_h/image.height) : 1;
    float place[4]={ (float)(image.width*fit/scale), (float)(image.height*fit/scale), scale/notice.width, scale/notice.height };
    [encoder setRenderPipelineState:pipeline];
    [encoder setFragmentTexture:image atIndex:0]; [encoder setFragmentTexture:notice atIndex:1];
    [encoder setFragmentBytes:place length:sizeof place atIndex:0];
    [encoder drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:3];
    [encoder endEncoding];
    return YES;
}

/* Display rate as the screen saw it: each drawable's presentedTime.  Logged
 * with the 600-frame statistics. */
static _Atomic uint64_t g_shown, g_shown_first_ns, g_shown_last_ns;
static void count_shown(id<CAMetalDrawable> drawable, int frame)
{
    if (frame>=0) [drawable addPresentedHandler:^(id<MTLDrawable> d) { atomic_store(&g_ft[frame].shown,(uint64_t)(d.presentedTime*1e9)); }];
    [drawable addPresentedHandler:^(id<MTLDrawable> d) {
        CFTimeInterval t=d.presentedTime;
        if (t<=0) return;
        uint64_t ns=(uint64_t)(t*1e9);
        uint64_t zero=0;
        atomic_compare_exchange_strong(&g_shown_first_ns,&zero,ns);
        atomic_store(&g_shown_last_ns,ns);
        atomic_fetch_add(&g_shown,1);
    }];
}

/* ---- Presenting from a separate thread (default; X2_PRESENT_THREAD=0 off) ----
 * A layer has three drawables.  One taken when the CPU finishes a frame is
 * held while the GPU renders it, until the system has composited it (about
 * two refreshes after the GPU is done when anything overlaps the layer) and
 * until the next frame replaces it on screen: 66 ms for a 17 ms frame, so
 * three drawables carried 45 frames/s however fast the CPU and GPU were
 * (measured with X2_FRAME_TRACE).  Here the frame is copied to an image of
 * our own, and a serial queue takes the drawable only once the GPU has
 * finished the frame.  An image is free again when its copy to the drawable
 * completed; Present waits for a free one, which paces the game. */
enum { PRESENT_IMAGES=3 };
static id<MTLTexture> g_present_image[PRESENT_IMAGES], g_present_made[PRESENT_IMAGES];   /* the frame, and the interpolated one shown before it */
static _Atomic int g_present_busy[PRESENT_IMAGES];
static dispatch_semaphore_t g_present_free;
static dispatch_queue_t g_present_thread;
static id<MTLCommandQueue> g_present_queue;
static BOOL present_threaded(void)
{
    static int on=-1;
    if (on<0) {
        const char *e=getenv("X2_PRESENT_THREAD"); on=!(e && e[0]=='0');
        if (on) {
            g_present_free=dispatch_semaphore_create(PRESENT_IMAGES);
            g_present_thread=dispatch_queue_create("x2.present",dispatch_queue_attr_make_with_qos_class(DISPATCH_QUEUE_SERIAL,QOS_CLASS_USER_INTERACTIVE,0));
            g_present_queue=[g_device newCommandQueue];
        }
    }
    return on;
}
static void release_present_image(int k) { atomic_store(&g_present_busy[k],0); dispatch_semaphore_signal(g_present_free); }
/* The caller holds one count of g_present_free. */
static int take_present_image(id<MTLTexture> back)
{
    int k=0;
    while (atomic_load(&g_present_busy[k])) k=(k+1)%PRESENT_IMAGES;     /* one is free: the count says so */
    id<MTLTexture> t=g_present_image[k];
    if (!t || t.width!=back.width || t.height!=back.height) {
        MTLTextureDescriptor *d=[MTLTextureDescriptor texture2DDescriptorWithPixelFormat:g_layer.pixelFormat width:back.width height:back.height mipmapped:NO];
        d.storageMode=MTLStorageModePrivate; d.usage=MTLTextureUsageRenderTarget|MTLTextureUsageShaderRead;
        t=[g_device newTextureWithDescriptor:d];
        if (!t) { failed("presentation image allocation failed"); return -1; }
        g_present_image[k]=t;
    }
    atomic_store(&g_present_busy[k],1);
    return k;
}
/* ---- Upscaling (X2_UPSCALE=1, MetalFX spatial scaler) ----
 * A frame smaller than the screen is enlarged to the largest size of its shape
 * that fits the screen's pixels, instead of by the compositor's bilinear
 * filter.  It works on the finished image, so it needs nothing from the game;
 * the UI is enlarged with it.  Presentation thread only. */
void x2_metal_set_screen(double w, double h) { g_screen_w=MAX(w,h); g_screen_h=MIN(w,h); }
#ifdef X2_HAVE_METALFX_FI
static id<MTLTexture> upscaled(id<MTLCommandBuffer> cmd, id<MTLTexture> image)
{
    static int on=-1; static id g_scaler; static id<MTLTexture> out; static NSUInteger iw, ih;
    if (on<0) { const char *e=getenv("X2_UPSCALE"); on=e && e[0]=='1' && g_screen_w>0; }
    if (!on) return nil;
    if (@available(iOS 16.0, *)) {
        if (image.width!=iw || image.height!=ih) {
            iw=image.width; ih=image.height; g_scaler=nil; out=nil;
            double k=MIN(g_screen_w/(double)iw,g_screen_h/(double)ih);
            NSUInteger w=(NSUInteger)(iw*k+0.5)&~1ul, h=(NSUInteger)(ih*k+0.5)&~1ul;
            if (k<=1.02) return nil;
            if (![MTLFXSpatialScalerDescriptor supportsDevice:g_device]) { fprintf(stderr,"x2 Metal: upscaling not supported on this GPU\n"); on=0; return nil; }
            MTLFXSpatialScalerDescriptor *d=[MTLFXSpatialScalerDescriptor new];
            d.colorTextureFormat=image.pixelFormat; d.outputTextureFormat=image.pixelFormat;
            d.inputWidth=iw; d.inputHeight=ih; d.outputWidth=w; d.outputHeight=h;
            d.colorProcessingMode=MTLFXSpatialScalerColorProcessingModePerceptual;
            id<MTLFXSpatialScaler> made=[d newSpatialScalerWithDevice:g_device];
            MTLTextureDescriptor *t=[MTLTextureDescriptor texture2DDescriptorWithPixelFormat:image.pixelFormat width:w height:h mipmapped:NO];
            t.storageMode=MTLStorageModePrivate; t.usage=made.outputTextureUsage|MTLTextureUsageShaderRead;
            if (made) out=[g_device newTextureWithDescriptor:t];
            if (!made || !out || (made.colorTextureUsage & ~image.usage)) {
                fprintf(stderr,"x2 Metal: upscaler not made (color usage %#lx)\n",(unsigned long)made.colorTextureUsage); on=0; return nil;
            }
            g_scaler=made;
            fprintf(stderr,"x2 Metal: upscaling %lux%lu to %lux%lu\n",(unsigned long)iw,(unsigned long)ih,(unsigned long)w,(unsigned long)h);
        }
        id<MTLFXSpatialScaler> scaler=g_scaler; if (!scaler) return nil;
        scaler.colorTexture=image; scaler.outputTexture=out;
        scaler.inputContentWidth=iw; scaler.inputContentHeight=ih;
        [scaler encodeToCommandBuffer:cmd];
        return out;
    }
    return nil;
}
#else
static id<MTLTexture> upscaled(id<MTLCommandBuffer> cmd, id<MTLTexture> image) { (void)cmd; (void)image; return nil; }
#endif
/* One image on screen: with at>0 (CACurrentMediaTime) not before that moment,
 * else at least hold_s after the one before it.  Presentation thread only. */
static BOOL show_image(id<MTLTexture> image, double hold_s, double at, int traced, void (^done)(void))
{
    /* A drawable is taken shortly before it is due, not held while waiting. */
    double early=at>0 ? at-0.012-CACurrentMediaTime() : 0;
    if (early>0) usleep((useconds_t)(MIN(early,0.1)*1e6));
    id<MTLCommandBuffer> cmd=[g_present_queue commandBuffer];
    id<MTLTexture> large=cmd?upscaled(cmd,image):nil;
    if (large) image=large;
    CGSize size=CGSizeMake(image.width,image.height);
    if (!CGSizeEqualToSize(g_layer.drawableSize,size)) g_layer.drawableSize=size;
    id<CAMetalDrawable> drawable=[g_layer nextDrawable];
    if (traced>=0) g_ft[traced].got=now_ns();
    if (!drawable) cmd=nil;
    /* No drawable (the application is in the background): the frame is dropped. */
    if (!cmd || !show_picture(cmd,image,drawable.texture)) return NO;
    count_shown(drawable,traced);
    if (at>0) [cmd presentDrawable:drawable atTime:at];
    else if (hold_s>0) [cmd presentDrawable:drawable afterMinimumDuration:hold_s];
    else [cmd presentDrawable:drawable];
    if (done) [cmd addCompletedHandler:^(id<MTLCommandBuffer> b) { (void)b; done(); }];
    ft_commit(cmd,traced);
    [cmd commit];
    return YES;
}
/* Shows image k once `frame`, the command buffer that fills it, completed;
 * with made, the interpolated image of that slot goes before it.  period_s>0:
 * the frame limit is no whole number of refreshes (45 frames/s at 120 Hz), and
 * a minimum duration would round each frame up (to 40, or 30 interpolated);
 * frames then follow a timetable, each within a refresh of its moment. */
static void present_later(id<MTLCommandBuffer> frame, int k, BOOL made, double hold_s, double period_s, int traced)
{
    id<MTLTexture> image=g_present_image[k], before=made?g_present_made[k]:nil;
    dispatch_async(g_present_thread, ^{
        @autoreleasepool {
            [frame waitUntilCompleted];
            double at=0;
            if (period_s>0) {
                static double due; double now=CACurrentMediaTime();
                if (due<now-period_s || due>now+2*period_s) due=now;    /* fell behind, or the clock of an older run */
                at=due; due+=period_s;
            }
            if (before) show_image(before,hold_s,at,-1,nil);
            if (!show_image(image,hold_s,at>0 && before ? at+period_s/2 : at,traced,^{ release_present_image(k); })) release_present_image(k);
        }
    });
}

/* A BGRA8 image to Documents/<name>. */
static int write_bmp(NSString *name, const void *pixels, uint32_t w, uint32_t h)
{
    NSString *docs=NSSearchPathForDirectoriesInDomains(NSDocumentDirectory,NSUserDomainMask,YES).firstObject;
    NSString *path=[docs stringByAppendingPathComponent:name];
    /* BITMAPFILEHEADER + BITMAPINFOHEADER; a negative height means top row first. */
    uint8_t head[54]={'B','M'}; uint32_t v, size=w*h*4; int32_t up=-(int32_t)h; uint16_t n;
    v=54+size; memcpy(head+2,&v,4); v=54; memcpy(head+10,&v,4); v=40; memcpy(head+14,&v,4);
    memcpy(head+18,&w,4); memcpy(head+22,&up,4); n=1; memcpy(head+26,&n,2); n=32; memcpy(head+28,&n,2);
    FILE *f=fopen(path.fileSystemRepresentation,"wb");
    int ok=f && fwrite(head,54,1,f)==1 && fwrite(pixels,size,1,f)==1;
    if (f && fclose(f)) ok=0;
    return ok;
}

/* X2_FLASH_LOG=<n>[:<from s>]: looks for frames that flash.  Every presented image is
 * reduced to a grid of tiles (its mip level 7) and Documents/x2_flash.csv gets
 * one line per frame: seconds since the guest entry, frame number, mean
 * brightness 0..255, mean tile difference to the previous frame (d1) and to
 * the one before it (d2).  A single odd frame shows as a large d1 twice with a
 * small d2 after it.  The first n such frames go to
 * Documents/x2_flash_<k>_odd.bmp, the frame after each to x2_flash_<k>_next.bmp
 * (8 MB each); 0 writes the lines only. */
enum { FLASH_RING=8, FLASH_LEVEL=7 };
static void flash_log(id<MTLCommandBuffer> cmd, id<MTLTexture> image)
{
    static int images=-2; static id<MTLTexture> mips; static id<MTLBuffer> full[FLASH_RING], tiles[FLASH_RING];
    static uint64_t frame; static FILE *csv; static double flash_from;
    if (images==-2) {
        const char *e=getenv("X2_FLASH_LOG"); images=e && *e ? atoi(e) : -1; if (e && (e=strchr(e,':'))) flash_from=atof(e+1);
        if (images>=0) {
            NSString *docs=NSSearchPathForDirectoriesInDomains(NSDocumentDirectory,NSUserDomainMask,YES).firstObject;
            csv=fopen([docs stringByAppendingPathComponent:@"x2_flash.csv"].fileSystemRepresentation,"w");
            if (csv) fprintf(csv,"t,frame,mean,d1,d2\n"); else images=-1;
        }
    }
    if (images<0 || image.pixelFormat!=MTLPixelFormatBGRA8Unorm) return;
    uint32_t w=(uint32_t)image.width, h=(uint32_t)image.height;
    uint32_t tw=MAX(w>>FLASH_LEVEL,1u), th=MAX(h>>FLASH_LEVEL,1u), count=tw*th;
    if (count>4096) return;
    if (!mips || mips.width!=w || mips.height!=h) {
        MTLTextureDescriptor *d=[MTLTextureDescriptor texture2DDescriptorWithPixelFormat:image.pixelFormat width:w height:h mipmapped:YES];
        d.storageMode=MTLStorageModePrivate; d.usage=MTLTextureUsageShaderRead|MTLTextureUsageRenderTarget;
        mips=d.mipmapLevelCount>FLASH_LEVEL ? [g_device newTextureWithDescriptor:d] : nil;
        for (int i=0;i<FLASH_RING;i++) {
            tiles[i]=[g_device newBufferWithLength:4096*4 options:MTLResourceStorageModeShared];
            full[i]=images>0 ? [g_device newBufferWithLength:(NSUInteger)w*h*4 options:MTLResourceStorageModeShared] : nil;
        }
        if (!mips) return;
    }
    uint64_t n=frame++; int slot=(int)(n%FLASH_RING);
    id<MTLBuffer> tile=tiles[slot], now=full[slot], before=full[(slot+FLASH_RING-1)%FLASH_RING];
    id<MTLBlitCommandEncoder> blit=[cmd blitCommandEncoder]; if (!blit) return;
    [blit copyFromTexture:image sourceSlice:0 sourceLevel:0 sourceOrigin:MTLOriginMake(0,0,0) sourceSize:MTLSizeMake(w,h,1)
                toTexture:mips destinationSlice:0 destinationLevel:0 destinationOrigin:MTLOriginMake(0,0,0)];
    [blit generateMipmapsForTexture:mips];
    [blit copyFromTexture:mips sourceSlice:0 sourceLevel:FLASH_LEVEL sourceOrigin:MTLOriginMake(0,0,0) sourceSize:MTLSizeMake(tw,th,1)
                 toBuffer:tile destinationOffset:0 destinationBytesPerRow:tw*4 destinationBytesPerImage:count*4];
    if (now) [blit copyFromTexture:image sourceSlice:0 sourceLevel:0 sourceOrigin:MTLOriginMake(0,0,0) sourceSize:MTLSizeMake(w,h,1)
                          toBuffer:now destinationOffset:0 destinationBytesPerRow:w*4 destinationBytesPerImage:(NSUInteger)w*h*4];
    [blit endEncoding];
    extern double x2_win64_since_entry(void);
    double at=x2_win64_since_entry();
    /* Handlers of one queue run in commit order. */
    [cmd addCompletedHandler:^(id<MTLCommandBuffer> done) {
        static uint8_t last[2][4096]; static double d1_before, mean_last[2]; static int saved;
        if (done.status!=MTLCommandBufferStatusCompleted) return;
        const uint8_t *p=tile.contents; uint8_t luma[4096]; double mean=0, d1=0, d2=0;
        for (uint32_t i=0;i<count;i++) {
            luma[i]=(uint8_t)((p[4*i]*29+p[4*i+1]*150+p[4*i+2]*77)>>8);
            mean+=luma[i]; d1+=abs(luma[i]-last[0][i]); d2+=abs(luma[i]-last[1][i]);
        }
        mean/=count; d1/=count; d2/=count;
        memcpy(last[1],last[0],count); memcpy(last[0],luma,count);
        fprintf(csv,"%.3f,%llu,%.1f,%.2f,%.2f\n",at,(unsigned long long)n,mean,d1,d2);
        if (n%60==0) fflush(csv);
        /* The frame before is odd if its brightness lies off the line between
         * its neighbours: also seen while the camera turns (d2 is large then). */
        double odd=mean_last[0]-(mean_last[1]+mean)/2; mean_last[1]=mean_last[0]; mean_last[0]=mean;
        if (n>1 && saved<images && ((d1>3 && d1_before>3 && d2<d1/3) || (odd>2 || odd<-2)) && at>flash_from) {
            saved++;
            write_bmp([NSString stringWithFormat:@"x2_flash_%02d_odd.bmp",saved],before.contents,w,h);
            write_bmp([NSString stringWithFormat:@"x2_flash_%02d_next.bmp",saved],now.contents,w,h);
            fprintf(stderr,"x2 Metal: flash %d at t=%.2f frame %llu\n",saved,at,(unsigned long long)n-1);
        }
        d1_before=d1;
    }];
}

/* X2_SHOT=<t>[,<t>...] (seconds since the guest entry, up to 16): the presented
 * image goes to Documents/x2_shot_<t>.bmp, the interpolated frame before it to
 * x2_shot_<t>_made.bmp and the UI layer it was given, bytes as they are in the
 * texture (alpha included), to x2_shot_<t>_ui.bmp.  The system screenshot service
 * times out over Wi-Fi while the game runs at full load. */
static int g_shot=-1, g_shots;       /* the shot this present takes, or -1; shots taken so far */
/* Once at the start of a present, so that all its images show the same frame. */
static void shot_begin(void)
{
    extern double x2_win64_since_entry(void);
    static double at[16]; static int count=-1, next;
    if (count<0) {
        count=0;
        for (const char *p=getenv("X2_SHOT"); p && *p && count<16; ) {
            char *end; double t=strtod(p,&end);
            if (end==p) break;
            at[count++]=t; p=*end==',' ? end+1 : end;
        }
    }
    g_shot=next<count && x2_win64_since_entry()>=at[next] ? (int)at[next++] : -1;
    g_shots=next;
}
static void save_shot(id<MTLCommandBuffer> cmd, id<MTLTexture> image, const char *suffix)
{
    if (g_shot<0) return;
    NSString *name=[NSString stringWithFormat:@"%d%s",g_shot,suffix];
    uint32_t w=(uint32_t)image.width, h=(uint32_t)image.height, row=w*4, size=row*h;
    if (format_bytes(image.pixelFormat)!=4) { fprintf(stderr,"x2 Metal: shot %s: unexpected format\n",name.UTF8String); return; }
    id<MTLBuffer> out=[g_device newBufferWithLength:size options:MTLResourceStorageModeShared];
    id<MTLBlitCommandEncoder> blit=out?[cmd blitCommandEncoder]:nil;
    if (!blit) return;
    [blit copyFromTexture:image sourceSlice:0 sourceLevel:0 sourceOrigin:MTLOriginMake(0,0,0) sourceSize:MTLSizeMake(w,h,1)
                 toBuffer:out destinationOffset:0 destinationBytesPerRow:row destinationBytesPerImage:size];
    [blit endEncoding];
    [cmd addCompletedHandler:^(id<MTLCommandBuffer> done) {
        if (done.status!=MTLCommandBufferStatusCompleted) return;
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY,0), ^{
            int ok=write_bmp([NSString stringWithFormat:@"x2_shot_%@.bmp",name],out.contents,w,h);
            fprintf(stderr,"x2 Metal: shot %s %s\n",name.UTF8String,ok?"saved":"could not be written");
        });
    }];
}

/* ---- Frame interpolation (X2_FRAME_INTERP=1, MetalFX, iOS 26+) ----
 * Each game frame N shows two images: a frame MetalFX interpolates between N-1
 * and N, then N itself.  Both are made in the frame's command buffer and shown
 * by the presentation thread, each for half the game's frame time in whole
 * refreshes (fi_hold): a 120 Hz display takes up to 60 game frames/s, a 60 Hz
 * one 30.  X2_FPS_LIMIT=30 gives an even 30 to 60.
 * This adds one game frame of latency.  Without the game's motion vectors
 * and depth (X2_FI_MOTION below) the interpolator gets far depth and zero
 * motion: the pipeline and pacing work, moving content blends instead of
 * moving. */
static int g_fi_on=-1;
/* X2_FI_MOTION=<ps key prefix>:<color target>: the game's motion vectors are
 * that target of the draw whose pixel shader matches (captured each frame).
 * Depth is the most recent depth attachment of the same size before it.
 * X2_FI_MOTION_SCALE=sx,sy: multiplies the stored vectors by sx*width,
 * sy*height to give MetalFX's pixels from the current to the previous frame.
 * X2_FI_CAMERA=near,far,fov_degrees and X2_FI_DEPTH_REVERSED=1 describe the
 * depth buffer.  Game-specific values come from the profile ([shell.env]). */
static id<MTLTexture> g_fi_motion_src, g_fi_depth_src, g_recent_depth[4];
static unsigned g_recent_depth_next;
/* X2_FI_UI=<ps key prefix>:<color target>: draws with that pixel shader build a
 * layer that holds only the UI, which the game puts over the scene at the end.
 * The interpolated frame then shows the UI unmoved (fi_ui_mode).  The texture is kept between frames: in a frame
 * without UI the game only clears it.  The layer's alpha is what remains of
 * the scene. */
static id<MTLTexture> g_fi_ui_src;
static void fi_note_ui(X2MetalShader *ps, __unsafe_unretained id<MTLTexture> const *colors, uint32_t ncolor)
{
    static const char *spec; static size_t plen; static uint32_t target; static int init;
    if (!init) {
        init=1; spec=getenv("X2_FI_UI");
        const char *colon=spec?strchr(spec,':'):NULL;
        if (colon) { plen=(size_t)(colon-spec); target=(uint32_t)atoi(colon+1); } else spec=NULL;
    }
    if (!spec || !ps || target>=ncolor || !colors[target] || colors[target]==g_fi_ui_src) return;
    if (!strncmp(ps.key.UTF8String,spec,plen)) g_fi_ui_src=colors[target];
}
/* The frame without the UI, for the interpolator: were the UI in its input, it
 * would be moved with the scene behind it and leave ghosts beside the UI put
 * back afterwards.  The draw that puts the layer over the scene samples it; it
 * is repeated into g_fi_clean with an empty layer, and so is every later draw
 * of the frame that carries the result on to a target of the same size (a copy
 * just moves g_fi_clean_of), up to the backbuffer.  A game that blends the
 * layer over the target instead gives the target's contents before that draw.
 * g_fi_clean_of: the target it stands for, nil when this frame has none. */
static void *g_fi_clean, *g_fi_clean_next, *g_fi_no_ui;   /* a step reads the first and writes the second */
static void forget_targets(void);
static __unsafe_unretained id<MTLTexture> g_fi_clean_of;
static BOOL fi_same_resource(void **slot, X2MetalResource *like)
{
    X2MetalResource *have=(__bridge X2MetalResource *)*slot;
    x2_gpu_desc desc=like.desc;
    desc.initialized=1;      /* written whole before it is read; zeroing would take the backend lock again */
    if (have && have.desc.width==desc.width && have.desc.height==desc.height && have.desc.format==desc.format) return YES;
    if (have) { forget_targets(); destroy_resource(*slot); }
    *slot=create_resource(&desc);
    return *slot!=NULL;
}
/* X2_FI_LOG=1: the draws and copies between the UI and the first two presents after it. */
static int g_fi_log=-1;
static BOOL fi_log(void)
{
    if (g_fi_log<0) { const char *e=getenv("X2_FI_LOG"); g_fi_log=e && e[0]=='1' ? 2 : 0; }
    return g_fi_log>0 && g_fi_clean_of;
}
/* The slot in which a draw that covers a target of the UI layer's size samples `t`, or -1. */
static int fi_slot(const x2_gpu_draw *d, __unsafe_unretained id<MTLTexture> t)
{
    if (!t || d->count>6 || d->target_count!=1 || d->indirect || !d->targets[0]) return -1;
    __unsafe_unretained X2MetalResource *to=(__bridge X2MetalResource *)d->targets[0];
    if (to->_texture==t || d->target_subs[0] || to->_desc.width!=g_fi_ui_src.width || to->_desc.height!=g_fi_ui_src.height) return -1;
    for (uint32_t i=0;i<d->ps.texture_count;i++) {
        __unsafe_unretained X2MetalResource *r=(__bridge X2MetalResource *)d->ps.textures[i].resource;
        if (r && r->_texture==t) return (int)i;
    }
    return -1;
}
static int draw_one(const x2_gpu_draw *d);
/* Repeats `d`, which wrote its target from slot `slot`, with `instead` there. */
static void fi_repeat(const x2_gpu_draw *d, int slot, void *instead)
{
    static x2_gpu_draw copy;            /* large; under the backend lock */
    X2MetalResource *t=(__bridge X2MetalResource *)d->targets[0];
    if (!fi_same_resource(&g_fi_clean_next,t)) return;
    memcpy(&copy,d,offsetof(x2_gpu_draw,ps)+offsetof(x2_gpu_stage,textures)+d->ps.texture_count*sizeof d->ps.textures[0]);   /* a packet ends there */
    copy.targets[0]=g_fi_clean_next; copy.ps.textures[slot].resource=instead;
    if (!draw_one(&copy)) return;
    void *made=g_fi_clean_next; g_fi_clean_next=g_fi_clean; g_fi_clean=made;
    g_fi_clean_of=t.texture;
}
static int draw_with_ui(const x2_gpu_draw *d)
{
    if (!g_fi_ui_src) return draw_one(d);
    int ui=fi_slot(d,g_fi_ui_src), on=ui<0?fi_slot(d,g_fi_clean_of):-1;
    if (fi_log()) {
        X2MetalResource *t=d->target_count?(__bridge X2MetalResource *)d->targets[0]:nil;
        fprintf(stderr,"x2 Metal: after UI: ps %.16s count %u targets %u to %p %ux%u fmt %u blend %d, UI slot %d, frame slot %d\n",
                d->pixel_shader?((__bridge X2MetalShader *)d->pixel_shader).key.UTF8String:"-",d->count,d->target_count,
                (__bridge void *)t.texture,t.desc.width,t.desc.height,t.desc.format,(int)d->blend.targets[0].enable,ui,on);
    }
    if (ui<0 && on<0) return draw_one(d);
    @autoreleasepool {
        X2MetalResource *t=(__bridge X2MetalResource *)d->targets[0];
        BOOL blended=d->blend.targets[0].enable;
        if (ui>=0 && blended && fi_same_resource(&g_fi_clean,t) && settle(t)) {
            id<MTLBlitCommandEncoder> blit=blit_encoder(); if (!blit) return 0;
            live_read(t.texture);
            [blit copyFromTexture:t.texture toTexture:((__bridge X2MetalResource *)g_fi_clean).texture];
            [blit endEncoding];
            g_fi_clean_of=t.texture;
        }
        int ok=draw_one(d);
        if (!ok || blended) return ok;
        if (ui>=0) {
            void *old=g_fi_no_ui;
            if (!fi_same_resource(&g_fi_no_ui,(__bridge X2MetalResource *)d->ps.textures[ui].resource)) return ok;
            if (g_fi_no_ui!=old) {      /* all of the scene remains, no color */
                flush_clears(); end_render();
                MTLRenderPassDescriptor *none=[MTLRenderPassDescriptor renderPassDescriptor];
                none.colorAttachments[0].texture=((__bridge X2MetalResource *)g_fi_no_ui).texture;
                none.colorAttachments[0].loadAction=MTLLoadActionClear; none.colorAttachments[0].storeAction=MTLStoreActionStore;
                none.colorAttachments[0].clearColor=MTLClearColorMake(0,0,0,1);
                [[command() renderCommandEncoderWithDescriptor:none] endEncoding];
            }
            fi_repeat(d,ui,g_fi_no_ui);
        } else fi_repeat(d,on,g_fi_clean);
        return ok;
    }
}
/* A whole copy of the frame: the copy has the same frame without UI. */
static void fi_note_copy(__unsafe_unretained X2MetalResource *dst, __unsafe_unretained X2MetalResource *src, BOOL whole)
{
    if (!g_fi_clean_of) return;
    if (fi_log()) fprintf(stderr,"x2 Metal: after UI: copy %p to %p %ux%u whole %d\n",(__bridge void *)src->_texture,(__bridge void *)dst->_texture,dst->_desc.width,dst->_desc.height,(int)whole);
    if (whole && src->_texture==g_fi_clean_of) g_fi_clean_of=dst->_texture;
}
static void fi_note_pass(X2MetalShader *ps, __unsafe_unretained id<MTLTexture> const *colors, uint32_t ncolor, id<MTLTexture> depth)
{
    if (depth && g_recent_depth[(g_recent_depth_next+3)%4]!=depth) g_recent_depth[g_recent_depth_next++%4]=depth;
    static const char *spec; static size_t plen; static uint32_t target; static int init;
    if (!init) {
        init=1; spec=getenv("X2_FI_MOTION");
        const char *colon=spec?strchr(spec,':'):NULL;
        if (colon) { plen=(size_t)(colon-spec); target=(uint32_t)atoi(colon+1); } else spec=NULL;
    }
    if (!spec || !ps || target>=ncolor || !colors[target]) return;
    if (strncmp(ps.key.UTF8String,spec,plen)) return;
    id<MTLTexture> m=colors[target];
    g_fi_motion_src=m; g_fi_depth_src=nil;
    for (unsigned k=1;k<=4;k++) {
        id<MTLTexture> t=g_recent_depth[(g_recent_depth_next+4-k)%4];
        if (t && t.width==m.width && t.height==m.height) { g_fi_depth_src=t; break; }
    }
}
#ifdef X2_HAVE_METALFX_FI
static id g_fi;                                   /* id<MTLFXFrameInterpolator> */
static id<MTLTexture> g_fi_prev, g_fi_cur, g_fi_depth, g_fi_motion, g_fi_ui;
/* The UI layer of this frame as MetalFX takes it (color multiplied by opacity,
 * alpha is opacity); nil without one. */
static id<MTLTexture> fi_ui_layer(id<MTLCommandBuffer> cmd, id<MTLTexture> back)
{
    id<MTLTexture> src=g_fi_ui_src;
    if (!src || !g_fi_ui || src.width!=back.width || src.height!=back.height || src.sampleCount!=1) return nil;
    static id<MTLRenderPipelineState> pipeline;
    if (!pipeline) {
        id<MTLLibrary> library=builtin_library();
        MTLRenderPipelineDescriptor *d=[MTLRenderPipelineDescriptor new];
        d.vertexFunction=[library newFunctionWithName:@"x2_present_vs"];
        d.fragmentFunction=[library newFunctionWithName:@"x2_ui_opacity_ps"];
        d.colorAttachments[0].pixelFormat=g_fi_ui.pixelFormat;
        NSError *error=nil;
        if (d.vertexFunction && d.fragmentFunction) pipeline=[g_device newRenderPipelineStateWithDescriptor:d error:&error];
        if (!pipeline) { fprintf(stderr,"x2 Metal: UI layer pipeline failed: %s\n",error.localizedDescription.UTF8String ?: "entry missing"); g_fi_ui=nil; return nil; }
    }
    MTLRenderPassDescriptor *pass=[MTLRenderPassDescriptor renderPassDescriptor];
    pass.colorAttachments[0].texture=g_fi_ui;
    pass.colorAttachments[0].loadAction=MTLLoadActionDontCare;
    pass.colorAttachments[0].storeAction=MTLStoreActionStore;
    id<MTLRenderCommandEncoder> encoder=[cmd renderCommandEncoderWithDescriptor:pass];
    if (!encoder) return nil;
    [encoder setRenderPipelineState:pipeline]; live_read(src); [encoder setFragmentTexture:src atIndex:0];
    [encoder drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:3];
    [encoder endEncoding];
    return g_fi_ui;
}
/* How the UI layer is used (X2_FI_UI_MODE; a list "0,1,2" moves on with every
 * X2_SHOT, to compare them in one run):
 *   0  not at all: the UI moves with the scene behind it
 *   1  MetalFX takes the layer out of the frame and puts it back
 *   2  MetalFX puts the layer over a frame it takes to be without UI
 *   3  as 1 with an empty layer (diagnostic)
 *   4  MetalFX does not see it; afterwards the pixels the UI covers are
 *      taken from the real frame
 *   5  MetalFX gets the frame without UI (g_fi_clean), then the UI is put back;
 *      as 4 in a frame that has none (default) */
static int fi_ui_mode(void)
{
    static int modes[16], n;
    if (!n) for (const char *p=getenv("X2_FI_UI_MODE") ?: "5"; n<16; ) { char *end; int v=(int)strtol(p,&end,10); if (end==p) { if (!n) modes[n++]=5; break; } modes[n++]=v; if (*end!=',') break; p=end+1; }
    return modes[MIN(g_shots-(g_shot>=0),n-1)];
}
static BOOL fi_ui_over(id<MTLCommandBuffer> cmd, id<MTLTexture> real, id<MTLTexture> clean, id<MTLTexture> target)
{
    id<MTLTexture> src=g_fi_ui_src;
    if (!src || src.width!=real.width || src.height!=real.height || src.sampleCount!=1) return YES;
    static id<MTLRenderPipelineState> pipelines[2];
    __strong id<MTLRenderPipelineState> *made=&pipelines[clean!=nil], pipeline=*made;
    if (!pipeline) {
        id<MTLLibrary> library=builtin_library();
        MTLRenderPipelineDescriptor *d=[MTLRenderPipelineDescriptor new];
        d.vertexFunction=[library newFunctionWithName:@"x2_present_vs"];
        d.fragmentFunction=[library newFunctionWithName:clean?@"x2_ui_restore_ps":@"x2_ui_over_ps"];
        d.colorAttachments[0].pixelFormat=target.pixelFormat;
        d.colorAttachments[0].blendingEnabled=!clean;
        d.colorAttachments[0].sourceRGBBlendFactor=MTLBlendFactorSourceAlpha;
        d.colorAttachments[0].destinationRGBBlendFactor=MTLBlendFactorOneMinusSourceAlpha;
        d.colorAttachments[0].sourceAlphaBlendFactor=MTLBlendFactorZero;
        d.colorAttachments[0].destinationAlphaBlendFactor=MTLBlendFactorOne;
        NSError *error=nil;
        if (d.vertexFunction && d.fragmentFunction) pipeline=[g_device newRenderPipelineStateWithDescriptor:d error:&error];
        if (!pipeline) { fprintf(stderr,"x2 Metal: UI overlay pipeline failed: %s\n",error.localizedDescription.UTF8String ?: "entry missing"); return NO; }
        *made=pipeline;
    }
    MTLRenderPassDescriptor *pass=[MTLRenderPassDescriptor renderPassDescriptor];
    pass.colorAttachments[0].texture=target;
    pass.colorAttachments[0].loadAction=MTLLoadActionLoad;
    pass.colorAttachments[0].storeAction=MTLStoreActionStore;
    id<MTLRenderCommandEncoder> encoder=[cmd renderCommandEncoderWithDescriptor:pass];
    if (!encoder) return NO;
    [encoder setRenderPipelineState:pipeline]; live_read(src);
    [encoder setFragmentTexture:src atIndex:0]; [encoder setFragmentTexture:real atIndex:1];
    if (clean) [encoder setFragmentTexture:clean atIndex:2];
    [encoder drawPrimitives:MTLPrimitiveTypeTriangle vertexStart:0 vertexCount:3];
    [encoder endEncoding];
    return YES;
}
static BOOL g_fi_have_prev;
static uint64_t g_fi_last_ns, g_fi_frames;

static MTLPixelFormat g_fi_depth_fmt, g_fi_motion_fmt;
static BOOL fi_prepare(id<MTLTexture> back) API_AVAILABLE(ios(26.0))
{
    NSUInteger w=back.width, h=back.height;
    BOOL game=g_fi_motion_src && g_fi_depth_src && g_fi_motion_src.width==w && g_fi_motion_src.height==h;
    MTLPixelFormat df=game?g_fi_depth_src.pixelFormat:MTLPixelFormatDepth32Float;
    MTLPixelFormat mf=game?g_fi_motion_src.pixelFormat:MTLPixelFormatRG16Float;
    if (g_fi && g_fi_cur.width==w && g_fi_cur.height==h && g_fi_cur.pixelFormat==back.pixelFormat &&
        df==g_fi_depth_fmt && mf==g_fi_motion_fmt) return YES;
    g_fi=nil; g_fi_have_prev=NO;
    if (![MTLFXFrameInterpolatorDescriptor supportsDevice:g_device]) {
        fprintf(stderr,"x2 Metal: frame interpolation not supported on this GPU\n"); g_fi_on=0; return NO;
    }
    MTLFXFrameInterpolatorDescriptor *d=[MTLFXFrameInterpolatorDescriptor new];
    d.colorTextureFormat=back.pixelFormat; d.outputTextureFormat=g_layer.pixelFormat;
    d.depthTextureFormat=df; d.motionTextureFormat=mf; g_fi_depth_fmt=df; g_fi_motion_fmt=mf;
    d.uiTextureFormat=MTLPixelFormatRGBA8Unorm;
    d.inputWidth=w; d.inputHeight=h; d.outputWidth=w; d.outputHeight=h;
    id<MTLFXFrameInterpolator> fi=[d newFrameInterpolatorWithDevice:g_device];
    if (!fi) { fprintf(stderr,"x2 Metal: frame interpolator creation failed (%lux%lu fmt %lu)\n",
                       (unsigned long)w,(unsigned long)h,(unsigned long)back.pixelFormat); g_fi_on=0; return NO; }
    MTLTextureDescriptor *t=[MTLTextureDescriptor texture2DDescriptorWithPixelFormat:back.pixelFormat width:w height:h mipmapped:NO];
    t.storageMode=MTLStorageModePrivate; t.usage=fi.colorTextureUsage|MTLTextureUsageShaderRead;
    g_fi_prev=[g_device newTextureWithDescriptor:t]; g_fi_cur=[g_device newTextureWithDescriptor:t];
    for (int i=0;i<PRESENT_IMAGES;i++) g_present_made[i]=nil;
    t.pixelFormat=MTLPixelFormatRGBA8Unorm; t.usage=fi.uiTextureUsage|MTLTextureUsageRenderTarget|MTLTextureUsageShaderRead;
    g_fi_ui=[g_device newTextureWithDescriptor:t];
    t.pixelFormat=MTLPixelFormatDepth32Float; t.usage=fi.depthTextureUsage|MTLTextureUsageRenderTarget;
    g_fi_depth=[g_device newTextureWithDescriptor:t];
    t.pixelFormat=MTLPixelFormatRG16Float; t.usage=fi.motionTextureUsage|MTLTextureUsageRenderTarget;
    g_fi_motion=[g_device newTextureWithDescriptor:t];
    if (!g_fi_prev || !g_fi_cur || !g_fi_depth || !g_fi_motion) { g_fi_on=0; return failed("frame interpolation textures"); }
    /* Constant inputs: far depth, no motion. */
    id<MTLCommandBuffer> cmd=command();
    MTLRenderPassDescriptor *pass=[MTLRenderPassDescriptor renderPassDescriptor];
    pass.depthAttachment.texture=g_fi_depth; pass.depthAttachment.loadAction=MTLLoadActionClear;
    pass.depthAttachment.clearDepth=1.0; pass.depthAttachment.storeAction=MTLStoreActionStore;
    pass.colorAttachments[0].texture=g_fi_motion; pass.colorAttachments[0].loadAction=MTLLoadActionClear;
    pass.colorAttachments[0].clearColor=MTLClearColorMake(0,0,0,0); pass.colorAttachments[0].storeAction=MTLStoreActionStore;
    [[cmd renderCommandEncoderWithDescriptor:pass] endEncoding];
    g_fi=fi;
    fprintf(stderr,"x2 Metal: frame interpolation on, %lux%lu, color fmt %lu, %s (depth fmt %lu usage %#lx, motion fmt %lu usage %#lx)\n",
            (unsigned long)w,(unsigned long)h,(unsigned long)back.pixelFormat,game?"game depth and motion":"constant depth, zero motion",
            (unsigned long)df,(unsigned long)fi.depthTextureUsage,(unsigned long)mf,(unsigned long)fi.motionTextureUsage);
    return YES;
}
/* Encodes the frame between the last one and `back` into slot k's second image;
 * NO without a previous frame. */
static BOOL fi_encode(id<MTLCommandBuffer> cmd, id<MTLTexture> back, int k) API_AVAILABLE(ios(26.0))
{
    id<MTLFXFrameInterpolator> fi=g_fi;
    id<MTLTexture> out=g_present_made[k];
    if (!out || out.width!=back.width || out.height!=back.height) {
        MTLTextureDescriptor *d=[MTLTextureDescriptor texture2DDescriptorWithPixelFormat:g_layer.pixelFormat width:back.width height:back.height mipmapped:NO];
        d.storageMode=MTLStorageModePrivate; d.usage=fi.outputTextureUsage|MTLTextureUsageRenderTarget|MTLTextureUsageShaderRead;
        out=g_present_made[k]=[g_device newTextureWithDescriptor:d];
    }
    int ui_mode=fi_ui_mode();
    BOOL clean=ui_mode==5 && g_fi_clean_of && g_fi_clean_of==back &&
               ((__bridge X2MetalResource *)g_fi_clean).texture.pixelFormat==back.pixelFormat;
    if (fi_log()) { g_fi_log--; fprintf(stderr,"x2 Metal: after UI: present %p, frame without UI for %p\n",(__bridge void *)back,(__bridge void *)g_fi_clean_of); }
    if (g_fi_clean_of && ui_mode==5) {
        static uint64_t frames, used; used+=clean;
        if (++frames==1 || frames%1200==0)
            fprintf(stderr,"x2 Metal: interpolated without the UI in %llu of %llu frames with UI\n",(unsigned long long)used,(unsigned long long)frames);
    }
    g_fi_clean_of=nil;
    id<MTLBlitCommandEncoder> blit=[cmd blitCommandEncoder];
    live_read(back);
    [blit copyFromTexture:clean?((__bridge X2MetalResource *)g_fi_clean).texture:back toTexture:g_fi_cur];
    [blit endEncoding];
    uint64_t now=now_ns();
    BOOL made=NO;
    if (g_fi_have_prev && out) {
        BOOL game=g_fi_motion_src && g_fi_depth_src &&
             g_fi_motion_src.pixelFormat==g_fi_motion_fmt && g_fi_depth_src.pixelFormat==g_fi_depth_fmt;
        static float sx=1, sy=1, cam[3]={0.1f,1000.0f,60.0f}; static int rev, init;
        if (!init) {
            init=1;
            const char *e=getenv("X2_FI_MOTION_SCALE"); if (e) sscanf(e,"%f,%f",&sx,&sy);
            e=getenv("X2_FI_CAMERA"); if (e) sscanf(e,"%f,%f,%f",&cam[0],&cam[1],&cam[2]);
            e=getenv("X2_FI_DEPTH_REVERSED"); rev=e && e[0]=='1';
        }
        fi.colorTexture=g_fi_cur; fi.prevColorTexture=g_fi_prev;
        fi.depthTexture=game?g_fi_depth_src:g_fi_depth; fi.motionTexture=game?g_fi_motion_src:g_fi_motion;
        fi.outputTexture=out;
        id<MTLTexture> ui=ui_mode>=1 && ui_mode<=3 ? fi_ui_layer(cmd,back) : nil;
        if (ui && ui_mode==3) {
            MTLRenderPassDescriptor *none=[MTLRenderPassDescriptor renderPassDescriptor];
            none.colorAttachments[0].texture=ui; none.colorAttachments[0].loadAction=MTLLoadActionClear;
            none.colorAttachments[0].clearColor=MTLClearColorMake(0,0,0,0); none.colorAttachments[0].storeAction=MTLStoreActionStore;
            [[cmd renderCommandEncoderWithDescriptor:none] endEncoding];
        }
        if (g_fi_ui_src) save_shot(cmd,g_fi_ui_src,"_ui");
        fi.uiTexture=ui; fi.isUITextureComposited=ui && ui_mode!=2;
        static int ui_told=-1; if (ui_mode!=ui_told && g_fi_ui_src) { ui_told=ui_mode; fprintf(stderr,"x2 Metal: frame interpolation UI mode %d\n",ui_mode); }
        fi.motionVectorScaleX=game?sx*(float)back.width:1; fi.motionVectorScaleY=game?sy*(float)back.height:1;
        fi.depthReversed=game && rev;
        fi.deltaTime=g_fi_last_ns ? (float)((now-g_fi_last_ns)/1e9) : 1.0f/30.0f;
        fi.nearPlane=cam[0]; fi.farPlane=cam[1]; fi.fieldOfView=cam[2];
        fi.aspectRatio=(float)back.width/(float)back.height;
        fi.jitterOffsetX=0; fi.jitterOffsetY=0;
        fi.shouldResetHistory=g_fi_frames==0;
        [fi encodeToCommandBuffer:cmd];
        made=ui_mode<4 || fi_ui_over(cmd,back,clean?g_fi_cur:nil,out);
        save_shot(cmd,out,"_made");
        g_fi_frames++;
    }
    id<MTLTexture> t=g_fi_prev; g_fi_prev=g_fi_cur; g_fi_cur=t;
    g_fi_motion_src=nil; g_fi_depth_src=nil;
    g_fi_have_prev=YES; g_fi_last_ns=now;
    return made;
}
#endif

/* The display's highest refresh rate; the shell sets it (UIKit knows it). */
static double g_refresh_hz=60;
void x2_metal_set_refresh(double hz) { if (hz>=30 && hz<=480) g_refresh_hz=hz; }
/* How long each of a game frame's two images stays, a little under a whole
 * number n of refreshes, at least half of min_s.  The frame time cannot tell n
 * on its own: showing two images for n refreshes each holds the game to 2n, so
 * a slow start would keep itself slow.  Every quarter second: when the game
 * waited for the display (waited_s of each Present), the display is what is
 * slow and n goes down; else n is half the frame time. */
__attribute__((unused)) static double fi_hold(double min_s, double waited_s)
{
    static uint64_t last; static double time_s, wait_s; static int count, n=1;
    uint64_t now=now_ns();
    double dt=last ? (now-last)/1e9 : 0, refresh=1.0/g_refresh_hz; last=now;
    if (dt>0 && dt<0.1) { time_s+=dt; wait_s+=waited_s; count++; }   /* a hitch says nothing about the frames after it */
    int least=(int)(min_s/2/refresh+0.01); if (least<1) least=1;
    if (time_s>0.25) {
        double frame=time_s/count; int was=n;
        if (wait_s>time_s*0.2) n--;
        else { int want=(int)(frame/2/refresh+0.3); if (want>n) n++; else if (want<n) n--; }
        if (n<least) n=least;
        if (n>8) n=8;
        static unsigned told; if (n!=was && told<200) { told++; fprintf(stderr,"x2 Metal: interpolated frames stay %d refreshes of %.0f Hz (game frame %.1f ms, waiting %.0f%%)\n",n,g_refresh_hz,1e3*frame,100*wait_s/time_s); }
        time_s=wait_s=0; count=0;
    }
    if (n<least) n=least;
    return n*refresh-0.001;
}

/* X2_FPS_LIMIT=30|45|60: each frame stays on screen at least 1/limit s
 * (presentDrawable:afterMinimumDuration:), so the display paces the game:
 * with no drawable free, nextDrawable blocks the next present.  0 or unset:
 * as fast as the game and the display allow. */
static double g_min_frame_s;

/* Per-thread CPU time per frame since the last report (every 600 presents):
 *   x2 threads: t=<s> ms/frame g-main 18.40 g380 16.10 ...
 * The kernel's own account (thread_info), so unlike the samplers it costs
 * nothing between reports and does not slow the threads it measures.  Guest
 * threads are named g<tid> / g-main (os/win64).  The busiest eight. */
static void report_thread_cpu(void)
{
    enum { MAXT = 256, SHOW = 8 };
    static uint64_t prev_id[MAXT], prev_ns[MAXT];
    static unsigned prev_n;
    uint64_t ids[MAXT], ns[MAXT], d[MAXT];
    char names[MAXT][24];
    unsigned m = 0;
    thread_act_array_t list;
    mach_msg_type_number_t n;
    if (task_threads(mach_task_self(), &list, &n) != KERN_SUCCESS) return;
    for (mach_msg_type_number_t i = 0; i < n; i++) {
        thread_identifier_info_data_t idi;
        thread_extended_info_data_t ext;
        mach_msg_type_number_t c1 = THREAD_IDENTIFIER_INFO_COUNT, c2 = THREAD_EXTENDED_INFO_COUNT;
        if (m < MAXT &&
            thread_info(list[i], THREAD_IDENTIFIER_INFO, (thread_info_t)&idi, &c1) == KERN_SUCCESS &&
            thread_info(list[i], THREAD_EXTENDED_INFO, (thread_info_t)&ext, &c2) == KERN_SUCCESS) {
            ids[m] = idi.thread_id;
            ns[m] = ext.pth_user_time + ext.pth_system_time;
            snprintf(names[m], sizeof names[m], "%s", ext.pth_name[0] ? ext.pth_name : "?");
            for (char *p = names[m]; *p; p++) if (*p == ' ') *p = '_';
            uint64_t before = 0;
            for (unsigned k = 0; k < prev_n; k++) if (prev_id[k] == ids[m]) { before = prev_ns[k]; break; }
            d[m] = ns[m] - before;
            m++;
        }
        mach_port_deallocate(mach_task_self(), list[i]);
    }
    vm_deallocate(mach_task_self(), (vm_address_t)list, n * sizeof *list);
    int first = prev_n == 0;
    memcpy(prev_id, ids, m * sizeof *ids); memcpy(prev_ns, ns, m * sizeof *ns); prev_n = m;
    if (first) return;                      /* the first report would count from thread start */
    char text[512]; int at = 0;
    for (int s = 0; s < SHOW; s++) {
        unsigned best = MAXT;
        for (unsigned k = 0; k < m; k++) if (d[k] && (best == MAXT || d[k] > d[best])) best = k;
        if (best == MAXT) break;
        at += snprintf(text + at, sizeof text - at, " %s %.2f", names[best], d[best] / 1e6 / 600.0);
        d[best] = 0;
        if (at >= (int)sizeof text) break;
    }
    extern double x2_win64_since_entry(void);
    fprintf(stderr, "x2 threads: t=%.1f ms/frame%s\n", x2_win64_since_entry(), text);
}

static int present(void *handle, uint32_t interval)
{
    BACKEND_LOCK;
    pp_frame();
    trim_chunks();
    static uint64_t frames, last_ns, last_submit_ns, last_submits, last_builds;
    static uint64_t present_count, pso_reported, passes_seen, clears_seen, merged_seen;
    if (present_count%600==599) {
        fprintf(stderr,"x2 Metal: per frame render passes %.1f, clear passes %.1f, clears merged %.1f (defer=%d) backbuffer %lux%lu\n",
                (g_render_passes-passes_seen)/600.0,(g_clear_passes-clears_seen)/600.0,(g_clears_merged-merged_seen)/600.0,
                (int)defer_clears(),(unsigned long)((__bridge X2MetalResource *)handle).texture.width,
                (unsigned long)((__bridge X2MetalResource *)handle).texture.height);
        passes_seen=g_render_passes; clears_seen=g_clear_passes; merged_seen=g_clears_merged;
        fprintf(stderr,"x2 Metal: per frame color loads skipped (target fully replaced) %.1f, %.1f MB\n",g_loads_elided/600.0,g_load_elided_bytes/6e8);
        g_loads_elided=g_load_elided_bytes=0;
        fprintf(stderr,"x2 Metal: per frame binding sets %.1f, repeated bindings skipped %.1f, constant offsets %.1f; chunks %u, moved to own memory %.1f\n",
                g_rc_sets/600.0,g_rc_skips/600.0,g_rc_offsets/600.0,g_chunk_count,g_chunk_moves/600.0);
        g_rc_offsets=g_chunk_moves=0;
        fprintf(stderr,"x2 Metal: per frame occlusion results read %.1f, no draw %.1f, zero %.1f, 1..16 samples %.1f\n",g_occ_reads/600.0,g_occ_nodraw/600.0,g_occ_zero/600.0,g_occ_small/600.0);
        fprintf(stderr,"x2 Metal: per frame attachment MB load %.1f store %.1f; untouched depth %.1f MB in %.1f passes, unwritten colors %.1f MB in %.1f passes; depth stored unwritten %.1f MB, stores later read %.1f MB, stores replaced unread %.1f MB\n",
                g_att_load/6e8,g_att_store/6e8,g_att_idle_depth/6e8,g_att_idle_depth_n/600.0,g_att_idle_color/6e8,g_att_idle_color_n/600.0,
                g_live_depth_unwritten/6e8,g_live_read/6e8,g_live_dead/6e8);
        if (att_liveness()) {
            fprintf(stderr,"x2 Metal: stores replaced unread, MB per frame by target:");
            for (unsigned g=0;g<32 && g_live_groups[g].bytes;g++)
                fprintf(stderr," %ux%u fmt %u %.1f;",g_live_groups[g].w,g_live_groups[g].h,g_live_groups[g].fmt,g_live_groups[g].bytes/6e8);
            fputc(10,stderr);
        }
        fprintf(stderr,"x2 Metal: BC fallback (typeless or no BC support): %llu textures, blocks kept %.1f MiB, decoded %.1f MiB; Metal allocated %.1f MiB",
                (unsigned long long)atomic_load(&g_bc_textures),atomic_load(&g_bc_cpu_bytes)/1048576.0,atomic_load(&g_bc_gpu_bytes)/1048576.0,
                g_device.currentAllocatedSize/1048576.0);
        fputc(10,stderr);
        {
            static const char *const names[X2_MEM_KINDS]={"targets/depth/UAV","textures","cbuffers","buffers","cbuffer versions","buffer versions"};
            uint64_t sum=atomic_load(&g_bc_gpu_bytes), total=g_device.currentAllocatedSize;
            fprintf(stderr,"x2 Metal: memory MiB (count):");
            for (int k=0;k<X2_MEM_KINDS;k++) {
                uint64_t b=atomic_load(&g_mem_bytes[k]); sum+=b;
                fprintf(stderr," %s %.1f (%llu)%s",names[k],b/1048576.0,(unsigned long long)atomic_load(&g_mem_count[k]),
                        k==X2_MEM_CBUFFER?"":";");
                if (k==X2_MEM_CBUFFER) fprintf(stderr," [D3D size %.1f, grown %llu times];",atomic_load(&g_cb_d3d_bytes)/1048576.0,
                                               (unsigned long long)atomic_load(&g_cb_grown));
            }
            fprintf(stderr," BC decoded %.1f; rest %.1f of %.1f\n",atomic_load(&g_bc_gpu_bytes)/1048576.0,
                    total>sum?(total-sum)/1048576.0:0.0,total/1048576.0);
            /* What iOS charges the process (phys_footprint), split by the
             * kernel's graphics ledger (Metal/IOSurface memory) and the host
             * malloc zones (guest HeapAlloc and host allocations); the rest is
             * anonymous mappings: guest VirtualAlloc, images, stacks. */
            task_vm_info_data_t vi; mach_msg_type_number_t vn=TASK_VM_INFO_COUNT;
            /* Walking every malloc block and every page of guest memory stops
             * all threads for about 100 ms: only on request. */
            X2_ENV_ONCE(memory_env, "X2_MEMORY_STATS");
            BOOL walk=memory_env && memory_env[0]=='1';
            malloc_statistics_t ms={0}; if (walk) malloc_zone_statistics(NULL,&ms);
            if (walk && x2_win64_valloc_stats) {
                uint64_t reserved,committed,resident; x2_win64_valloc_stats(&reserved,&committed,&resident);
                fprintf(stderr,"x2 Metal: guest VirtualAlloc MiB: reserved %.1f, committed %.1f, resident %.1f\n",
                        reserved/1048576.0,committed/1048576.0,resident/1048576.0);
            }
            uint64_t heap_bytes, heap_blocks;
            if (walk && x2_win64_heap_stats && x2_win64_heap_stats(&heap_bytes,&heap_blocks))
                fprintf(stderr,"x2 Metal: malloc MiB (blocks): guest heap %.2f (%llu), host %.2f (%llu)\n",heap_bytes/1048576.0,
                        (unsigned long long)heap_blocks,(ms.size_in_use-heap_bytes)/1048576.0,(unsigned long long)(ms.blocks_in_use-heap_blocks));
            if (task_info(mach_task_self(),TASK_VM_INFO,(task_info_t)&vi,&vn)==KERN_SUCCESS)
                fprintf(stderr,"x2 Metal: process footprint %.1f MiB (peak %.1f): graphics ledger %.1f (compressed %.1f), malloc in use %.1f, compressed total %.1f\n",
                        vi.phys_footprint/1048576.0,vi.ledger_phys_footprint_peak/1048576.0,
                        vi.ledger_tag_graphics_footprint/1048576.0,vi.ledger_tag_graphics_footprint_compressed/1048576.0,
                        ms.size_in_use/1048576.0,vi.compressed/1048576.0);
        }
        g_live_depth_unwritten=g_live_read=g_live_dead=0; memset(g_live_groups,0,sizeof g_live_groups);
        g_att_load=g_att_store=g_att_idle_depth=g_att_idle_color=g_att_idle_depth_n=g_att_idle_color_n=0;
        g_rc_sets=g_rc_skips=0; g_occ_reads=g_occ_zero=g_occ_small=g_occ_nodraw=0;
        uint64_t com_ns, com_n;
        x2_com_contention(&com_ns, &com_n);
        fprintf(stderr,"x2 Metal: per frame lock waits: backend %.2f ms (%.1f), COM table %.2f ms (%.1f)\n",
                g_backend_contended_ns/6e8,g_backend_contended_n/600.0,com_ns/6e8,com_n/600.0);
        g_backend_contended_ns=g_backend_contended_n=0;
        report_thread_cpu();
        {
            uint64_t n=atomic_exchange(&g_shown,0), a=atomic_exchange(&g_shown_first_ns,0), b=atomic_load(&g_shown_last_ns);
            if (n>1 && b>a) fprintf(stderr,"x2 Metal: shown on screen %.1f frames/s (%llu drawables)%s\n",
                                    (n-1)/((b-a)/1e9),(unsigned long long)n,g_fi_on>0?", frame interpolation on":"");
        }
        /* Top pass-break sites since the last report (line.sub: at the draw
         * site 1 = other depth, 2 = other mip/slice, 3 = other colors). */
        char text[512]; int at=0;
        for (int k=0;k<10;k++) {
            unsigned best=0;
            for (unsigned i=1;i<X2_BREAK_LINES*4;i++) if (g_break_count[i]>g_break_count[best]) best=i;
            if (!g_break_count[best]) break;
            at+=snprintf(text+at,sizeof text-at," %u.%u=%.1f",best/4,best%4,g_break_count[best]/600.0);
            g_break_count[best]=0;
            if (at>=(int)sizeof text) break;
        }
        memset(g_break_count,0,sizeof g_break_count);
        fprintf(stderr,"x2 Metal: pass breaks per frame by line:%s\n",at?text:" none");
    }
    if (++present_count%600==0 && g_pso_count!=pso_reported) {
        fprintf(stderr,"x2 Metal: PSO created %llu, compile total %.1f ms\n",
                (unsigned long long)g_pso_count,g_pso_ns/1e6);
        pso_reported=g_pso_count;
        pso_save();
    }
    X2_ENV_ONCE(trace, "X2_GFX_TRACE");
    if (trace && trace[0]=='1' && ++frames%60==0) {
        uint64_t now=now_ns();
        if (last_ns) fprintf(stderr,"x2 Metal: commits/frame=%.1f GPU wait share=%.0f%% pipelines built=%llu total=%lu\n",
                             (double)(g_submits-last_submits)/60.0,100.0*(double)(g_submit_ns-last_submit_ns)/(double)(now-last_ns),
                             (unsigned long long)(g_pipeline_builds-last_builds),(unsigned long)g_pipelines.count);
        if (last_ns) fprintf(stderr,"x2 Metal: draw ms/frame checks=%.1f pipeline=%.1f views=%.1f encoder=%.1f bind+draw=%.1f lock=%.1f\n",
                             g_phase_ns[0]/6e7,g_phase_ns[1]/6e7,g_phase_ns[2]/6e7,g_phase_ns[3]/6e7,g_phase_ns[4]/6e7,g_lock_wait_ns/6e7);
        memset(g_phase_ns,0,sizeof g_phase_ns); g_lock_wait_ns=0;
        last_ns=now; last_submit_ns=g_submit_ns; last_submits=g_submits; last_builds=g_pipeline_builds;
    }
    @autoreleasepool {
        X2MetalResource *r = (__bridge X2MetalResource *)handle;
        if (!g_layer) return failed("Metal layer is not attached");
        if (!r.texture || r.texture.textureType!=MTLTextureType2D || r.texture.sampleCount!=1)
            return failed("presentation requires a single-sample 2D backbuffer");
        MTLPixelFormat format=r.texture.pixelFormat;
        if (format!=MTLPixelFormatBGRA8Unorm && format!=MTLPixelFormatBGRA8Unorm_sRGB &&
            format!=MTLPixelFormatRGBA8Unorm && format!=MTLPixelFormatRGBA8Unorm_sRGB)
            return failed("presentation currently supports RGBA8/BGRA8 backbuffers");
        int traced=ft_frame();
        if (traced>=0) g_ft[traced].enter=now_ns();
        shot_begin();
        BOOL measure = x2_perf_get_mode() == X2_PERF_FULL;
        if (g_fi_on<0) { X2_ENV_ONCE(fi_env, "X2_FRAME_INTERP"); g_fi_on=fi_env && fi_env[0]=='1'; }
        double min_s = interval ? (double)interval / 60.0 : 0;
        if (min_s < g_min_frame_s) min_s = g_min_frame_s;
        uint64_t drawable_start=measure ? now_ns() : 0;
        id<MTLCommandBuffer> cmd=nil;
        if (g_fi_on>0 && !present_threaded()) { fprintf(stderr,"x2 Metal: frame interpolation needs the presentation thread\n"); g_fi_on=0; }
        if (present_threaded()) {
            flush_clears();
            end_render();
            /* With interpolation only one frame is under way to the display:
             * each more is a game frame of latency and no frame rate
             * (measured).  X2_FI_SLOTS=1..3, 3 as without interpolation. */
            static BOOL fewer; if (g_fi_on>0 && !fewer) {
                fewer=YES; const char *e=getenv("X2_FI_SLOTS");
                int slots=e && e[0]>='1' && e[0]<='3' ? e[0]-'0' : 1;
                for (int i=slots;i<PRESENT_IMAGES;i++) dispatch_semaphore_wait(g_present_free,DISPATCH_TIME_FOREVER);
            }
            uint64_t wait_start=now_ns();
            dispatch_semaphore_wait(g_present_free,DISPATCH_TIME_FOREVER);
            double waited=(now_ns()-wait_start)/1e9; (void)waited;
            if (measure) g_perf_gpu.wait_ns[X2_SYNC_DRAWABLE]+=now_ns()-drawable_start;
            int k=take_present_image(r.texture);
            if (k<0) { dispatch_semaphore_signal(g_present_free); return 0; }
            cmd=command();
            if (!cmd || !write_presented(cmd,r.texture,g_present_image[k])) { release_present_image(k); return cmd?0:failed("could not allocate Metal command buffer"); }
            BOOL made=NO; double hold=min_s;
#ifdef X2_HAVE_METALFX_FI
            if (@available(iOS 26.0, *)) if (g_fi_on>0) {
                if (fi_prepare(r.texture)) made=fi_encode(cmd,r.texture,k);
                hold=fi_hold(min_s,waited);
            }
#endif
            save_shot(cmd,g_present_image[k],"");
            flash_log(cmd,g_present_image[k]);
            if (!flush(NO, X2_SYNC_PRESENT)) { release_present_image(k); return 0; }
            double refreshes=min_s*g_refresh_hz;
            present_later(cmd,k,made,hold,fabs(refreshes-round(refreshes))>0.05 ? min_s : 0,traced);
        } else {
        g_layer.drawableSize = CGSizeMake(r.texture.width, r.texture.height);
        id<CAMetalDrawable> drawable = [g_layer nextDrawable];
        if (measure) g_perf_gpu.wait_ns[X2_SYNC_DRAWABLE]+=now_ns()-drawable_start;
        if (traced>=0) g_ft[traced].got=now_ns();
        if (!drawable) return failed("Metal drawable unavailable (application may be in background)");
        flush_clears();
        end_render();
        cmd = command(); if (!cmd) return failed("could not allocate Metal command buffer");
        static id<MTLTexture> plain;            /* in the layer's format */
        if (!plain || plain.width!=r.texture.width || plain.height!=r.texture.height) {
            MTLTextureDescriptor *d=[MTLTextureDescriptor texture2DDescriptorWithPixelFormat:g_layer.pixelFormat width:r.texture.width height:r.texture.height mipmapped:NO];
            d.storageMode=MTLStorageModePrivate; d.usage=MTLTextureUsageRenderTarget|MTLTextureUsageShaderRead;
            plain=[g_device newTextureWithDescriptor:d];
            if (!plain) return failed("presentation image allocation failed");
        }
        if (!write_presented(cmd,r.texture,plain) || !show_picture(cmd,plain,drawable.texture)) return 0;
        save_shot(cmd,drawable.texture,"");
        flash_log(cmd,drawable.texture);
        count_shown(drawable,ft_frame());
        if (min_s > 0) [cmd presentDrawable:drawable afterMinimumDuration:min_s];
        else [cmd presentDrawable:drawable];
        if (!flush(NO, X2_SYNC_PRESENT)) return 0;
        }
        /* Keep at most two frames queued ahead of the GPU.  X2_FRAMES_IN_FLIGHT=1
         * (diagnostic) waits for each frame before the next starts: content
         * that changes with it was overwritten while the GPU still read it. */
        [g_frames addObject:cmd];
        X2_ENV_ONCE(in_flight_env, "X2_FRAMES_IN_FLIGHT");
        NSUInteger in_flight=in_flight_env && in_flight_env[0]>='1' && in_flight_env[0]<='3' ? (NSUInteger)(in_flight_env[0]-'0') : 3;
        while (g_frames.count>in_flight-1) {
            uint64_t start=now_ns(); [g_frames[0] waitUntilCompleted];
            uint64_t elapsed=now_ns()-start;
            g_submit_ns+=elapsed;
            if (measure) g_perf_gpu.wait_ns[X2_SYNC_FRAME_QUEUE]+=elapsed;
            [g_frames removeObjectAtIndex:0];
        }
        ft_next();
        if (!command_error()) return 0;
        if (g_readback_trace) ++g_readback_frame;
        return 1;
    }
}
static NSString *shader_key(const void *dxbc, size_t length)
{
    if (length>UINT32_MAX) { failed("DXBC is too large"); return nil; }
    unsigned char digest[CC_SHA256_DIGEST_LENGTH]; CC_SHA256(dxbc,(CC_LONG)length,digest);
    char key[65]; for (unsigned i=0;i<sizeof digest;i++) snprintf(key+2*i,3,"%02x",digest[i]);
    return [NSString stringWithUTF8String:key];
}
/* Offline shaders ship either as shaders/<key>.metallib + .json, or packed in
 * shaders/x2_shaders.pack (one file keeps signing and installation fast):
 * "X2SP", version 1, count, then per entry a 64-byte hex key and u64 offset /
 * u32 size for the library and for the metadata, all little-endian. */
static NSData *g_pack;
static NSDictionary *g_pack_index;   /* key -> @[lib offset, lib size, json offset, json size] */
static void open_pack(void)
{
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        NSURL *url=[[NSBundle mainBundle] URLForResource:@"x2_shaders" withExtension:@"pack" subdirectory:@"shaders"];
        NSData *data=url?[NSData dataWithContentsOfURL:url options:NSDataReadingMappedAlways error:NULL]:nil;
        const uint8_t *p=data.bytes; uint32_t version=0, count=0;
        if (data.length<12 || memcmp(p,"X2SP",4)) return;
        memcpy(&version,p+4,4); memcpy(&count,p+8,4);
        if (version!=1 || count>(data.length-12)/88) return;
        NSMutableDictionary *index=[NSMutableDictionary dictionaryWithCapacity:count];
        for (uint32_t i=0;i<count;i++) {
            const uint8_t *e=p+12+88ull*i; uint64_t lib,json; uint32_t libSize,jsonSize;
            memcpy(&lib,e+64,8); memcpy(&libSize,e+72,4); memcpy(&json,e+76,8); memcpy(&jsonSize,e+84,4);
            if (lib>data.length || libSize>data.length-lib || json>data.length || jsonSize>data.length-json) return;
            NSString *key=[[NSString alloc] initWithBytes:e length:64 encoding:NSASCIIStringEncoding];
            if (key) index[key]=@[@(lib),@(libSize),@(json),@(jsonSize)];
        }
        g_pack=data; g_pack_index=index;
    });
}
static NSData *packed(NSString *key, BOOL library)
{
    open_pack();
    NSArray *entry=g_pack_index[key]; if (!entry) return nil;
    NSUInteger at=library?0:2;
    return [g_pack subdataWithRange:NSMakeRange([entry[at] unsignedLongLongValue],[entry[at+1] unsignedIntValue])];
}
/* The library of a pack entry.  An entry is a compiled library, or, from a build without the offline Metal compiler,
 * "X2MS", u32 flags (bit 0: fast math), u32 size and the MSL source as raw deflate: Metal compiles that here and the
 * system caches the result (GPU shader compilation, not CPU code generation).  Libraries made from source are kept,
 * so the warm-up and the draws share them. */
static BOOL is_source(NSData *entry) { return entry.length>=12 && !memcmp(entry.bytes,"X2MS",4); }
static _Atomic uint64_t g_msl_ns; static _Atomic unsigned g_msl_count;
static id<MTLLibrary> entry_library(NSData *entry, NSString *key, NSError **error)
{
    if (!is_source(entry)) {
        /* The block keeps the mapped pack alive for the dispatch data. */
        dispatch_data_t bytes=dispatch_data_create(entry.bytes,entry.length,NULL,^{ (void)entry; });
        return [g_device newLibraryWithData:bytes error:error];
    }
    static NSMutableDictionary<NSString *, id<MTLLibrary>> *made; static dispatch_once_t once;
    dispatch_once(&once,^{ made=[NSMutableDictionary dictionary]; });
    @synchronized (made) { id<MTLLibrary> known=made[key]; if (known) return known; }
    uint32_t flags, size; memcpy(&flags,(const char *)entry.bytes+4,4); memcpy(&size,(const char *)entry.bytes+8,4);
    NSData *text=[[entry subdataWithRange:NSMakeRange(12,entry.length-12)] decompressedDataUsingAlgorithm:NSDataCompressionAlgorithmZlib error:error];
    if (text.length!=size) return nil;
    NSString *source=[[NSString alloc] initWithData:text encoding:NSUTF8StringEncoding]; if (!source) return nil;
    MTLCompileOptions *options=[MTLCompileOptions new];
    options.languageVersion=MTLLanguageVersion3_1; options.fastMathEnabled=(flags&1)!=0;
    uint64_t t0=now_ns();
    id<MTLLibrary> library=[g_device newLibraryWithSource:source options:options error:error];
    atomic_fetch_add(&g_msl_ns,now_ns()-t0); atomic_fetch_add(&g_msl_count,1);
    if (library) @synchronized (made) { made[key]=library; }
    return library;
}
static NSDictionary *shader_interface(NSString *key)
{
    NSURL *url=[[NSBundle mainBundle] URLForResource:key withExtension:@"json" subdirectory:@"shaders"];
    NSData *data=url?[NSData dataWithContentsOfURL:url]:packed(key,NO);
    id metadata=data?[NSJSONSerialization JSONObjectWithData:data options:0 error:NULL]:nil;
    NSDictionary *interface=[metadata isKindOfClass:NSDictionary.class]?metadata[@"interface"]:nil;
    if (![interface isKindOfClass:NSDictionary.class] || [interface[@"abi_version"] unsignedIntValue]!=2 ||
        ![interface[@"inputs"] isKindOfClass:NSArray.class] || ![interface[@"outputs"] isKindOfClass:NSArray.class]) {
        snprintf(g_error,sizeof g_error,"offline shader metadata missing or incompatible: %s",key.UTF8String);
        return nil;
    }
    return interface;
}
/* The entry points of s.library; 0 with the error set when one is missing. */
static int shader_functions(X2MetalShader *s, uint32_t stage)
{
    NSDictionary *interface=s.interface;
    s.function = [s.library newFunctionWithName:@"main0"];
    MTLFunctionType expected = stage == 9 ? MTLFunctionTypeVertex : stage == 13 ? MTLFunctionTypeFragment : MTLFunctionTypeKernel;
    if (!s.function || s.function.functionType != expected) return failed("offline shader stage mismatch");
    if (stage == 14) return 1;
    NSString *depth24=stage==9 && [interface[@"depth24_passthrough"] boolValue]?@"x2_depth24_passthrough":interface[@"depth24_entry"];
    if (depth24) {
        s.depth24Function=[s.library newFunctionWithName:depth24];
        if (!s.depth24Function || s.depth24Function.functionType!=MTLFunctionTypeFragment)
            return failed("offline D24 shader entry is missing or incompatible");
    }
    if (interface[@"dual_source_entry"]) {
        s.dualSourceFunction=[s.library newFunctionWithName:interface[@"dual_source_entry"]];
        if (!s.dualSourceFunction || s.dualSourceFunction.functionType!=MTLFunctionTypeFragment)
            return failed("offline dual-source shader entry is missing or incompatible");
    }
    if (interface[@"dual_source_depth24_entry"]) {
        s.dualSourceDepth24Function=[s.library newFunctionWithName:interface[@"dual_source_depth24_entry"]];
        if (!s.dualSourceDepth24Function || s.dualSourceDepth24Function.functionType!=MTLFunctionTypeFragment)
            return failed("offline D24 dual-source shader entry is missing or incompatible");
    }
    return 1;
}
static void compile_shader(X2MetalShader *s)
{
    NSError *error=nil;
    s.uncompiled=NO;
    s.library=entry_library(packed(s.key,YES),s.key,&error);
    if (!s.library) failed(error.localizedDescription.UTF8String ?: "could not compile the shader source");
    if (!s.library || !shader_functions(s,[s.interface[@"stage"] isEqualToString:@"vs"]?9:13))
        fprintf(stderr,"x2 Metal: shader %s from source: %s\n",s.key.UTF8String,g_error);
}
static inline int shader_ready(X2MetalShader *s)
{
    if (s.uncompiled) compile_shader(s);
    return s.function!=nil;
}
static void *load_shader(const void *dxbc, size_t length, uint32_t stage)
{
    @autoreleasepool {
        /* 9 = vertex, 10 = hull, 11 = domain, 12 = geometry, 13 = pixel,
         * 14 = compute (D3D11 front-end object kinds). */
        if (stage < 9 || stage > 14) { failed("unknown shader stage"); return NULL; }
        static NSString *const stages[]={@"vs",@"hs",@"ds",@"gs",@"ps",@"cs"};
        NSString *key=shader_key(dxbc,length); if (!key) return NULL;
        NSDictionary *interface=shader_interface(key);
        if (!interface) {
            /* Bring-up: preserve the exact bytecode the pack lacks so the
             * offline pipeline can translate it (the plain dump can miss
             * shaders created late in startup). */
            const char *home=getenv("HOME");
            if (home) {
                char dir[1024], path[1200];
                snprintf(dir,sizeof dir,"%s/Documents/shader_missed",home);
                mkdir(dir,0755);
                snprintf(path,sizeof path,"%s/%s.dxbc",dir,key.UTF8String);
                FILE *f=fopen(path,"wb");
                if (f) { fwrite(dxbc,1,length,f); fclose(f); }
            }
            return NULL;
        }
        if (![interface[@"stage"] isEqualToString:stages[stage-9]]) { failed("shader metadata stage mismatch"); return NULL; }
        NSURL *url = [[NSBundle mainBundle] URLForResource:key
                                           withExtension:@"metallib" subdirectory:@"shaders"];
        /* Bring-up fallback when no offline Metal compiler is available: ship
         * the equivalent MSL source and let Metal compile it on device.  This
         * is GPU shader compilation, not host CPU code generation. */
        NSURL *metalURL = [[NSBundle mainBundle] URLForResource:key
                                                 withExtension:@"metal" subdirectory:@"shaders"];
        NSData *packedLibrary=url?nil:packed(key,YES);
        BOOL bare=stage>=10 && stage<=12;     /* code only as part of a mesh function (mesh_function) */
        if (!url && !packedLibrary && !metalURL && !bare) { snprintf(g_error,sizeof g_error,"offline shader cache missing: %s",key.UTF8String); return NULL; }
        NSError *error = nil; X2MetalShader *s = [X2MetalShader new];
        s.interface=interface;
        s.positionAttribute=interface[@"position_attribute"]?[interface[@"position_attribute"] intValue]:-1;
        uint32_t masks=0, slot=0;
        for (NSNumber *mask in interface[@"target_masks"]) if (slot<8) masks|=(mask.unsignedIntValue&15u)<<(4*slot++);
        s.targetMasks=masks;
        s.key=key; s.serial=++g_object_serial;
        NSMutableData *table=[NSMutableData data];
        for (NSDictionary *binding in interface[@"bindings"]) {
            x2_binding b={0}; NSString *kind=binding[@"kind"];
            b.slot=[binding[@"d3d_slot"] unsignedIntValue]; b.metal=[binding[@"metal_slot"] unsignedIntValue];
            if ([kind isEqualToString:@"cbv"]) {
                if (b.slot>=14 || b.metal>=31) { failed("invalid constant buffer metadata"); return NULL; }
                b.kind=X2_BIND_CBV; b.size=[binding[@"size"] unsignedIntValue];
            } else if ([kind isEqualToString:@"srv_texture"]) {
                if (b.slot>=128 || b.metal>=128) { failed("invalid texture metadata"); return NULL; }
                if (!binding[@"depth"]) { failed("shader texture typing metadata is missing; rebuild shaders"); return NULL; }
                b.kind=X2_BIND_SRV; b.depth=[binding[@"depth"] boolValue];
                b.dimension=binding[@"dimension"]?[binding[@"dimension"] unsignedIntValue]:4;
                NSString *sampled=binding[@"sampled"];
                b.sampled=[sampled isEqualToString:@"float"]?X2_SAMPLED_FLOAT:[sampled isEqualToString:@"int"]?X2_SAMPLED_INT:
                          [sampled isEqualToString:@"uint"]?X2_SAMPLED_UINT:0;
            } else if ([kind isEqualToString:@"srv_buffer"]) {
                if (b.slot>=128 || b.metal>=128) { failed("invalid buffer SRV metadata"); return NULL; }
                NSString *sampled=binding[@"sampled"];
                b.sampled=[sampled isEqualToString:@"float"]?X2_SAMPLED_FLOAT:[sampled isEqualToString:@"int"]?X2_SAMPLED_INT:
                          [sampled isEqualToString:@"uint"]?X2_SAMPLED_UINT:0;
                if (!b.sampled) { failed("shader buffer typing metadata is missing; rebuild shaders"); return NULL; }
                b.kind=X2_BIND_SRV_BUFFER;
            } else if ([kind isEqualToString:@"srv_raw"]) {
                b.kind=X2_BIND_SRV_RAW; b.size=[binding[@"size_index"] unsignedIntValue];
                if (b.slot>=128 || b.metal>=31 || b.size>=X2_RAW_BUFFERS) { failed("invalid raw buffer metadata"); return NULL; }
                s->sizesSlot=[interface[@"sizes_slot"] unsignedIntValue]; s->rawCount=MAX(s->rawCount,b.size+1);
                if (!interface[@"sizes_slot"] || s->sizesSlot>=31) { failed("raw buffer sizes slot is missing; rebuild shaders"); return NULL; }
            } else if ([kind isEqualToString:@"sampler"]) {
                if (b.slot>=16 || b.metal>=16) { failed("invalid sampler metadata"); return NULL; }
                b.kind=X2_BIND_SAMPLER;
            } else if ([kind isEqualToString:@"uav_texture"] || [kind isEqualToString:@"uav_buffer"]) {
                if (stage!=14 || b.slot>=8 || b.metal>=128) { failed("invalid UAV metadata"); return NULL; }
                BOOL buffer=[kind isEqualToString:@"uav_buffer"];
                b.kind=buffer?X2_BIND_UAV_BUFFER:X2_BIND_UAV_TEXTURE;
                b.dimension=buffer?1:[binding[@"dimension"] unsignedIntValue];
                NSString *sampled=binding[@"sampled"];
                b.sampled=[sampled isEqualToString:@"float"]?X2_SAMPLED_FLOAT:[sampled isEqualToString:@"int"]?X2_SAMPLED_INT:
                          [sampled isEqualToString:@"uint"]?X2_SAMPLED_UINT:0;
                if (!b.sampled) { failed("UAV typing metadata is missing; rebuild shaders"); return NULL; }
                b.atomic=binding[@"atomic_slot"]?[binding[@"atomic_slot"] unsignedIntValue]:UINT32_MAX;
                if (b.atomic!=UINT32_MAX && (!buffer || b.atomic>=31)) { failed("invalid UAV atomic buffer metadata"); return NULL; }
            } else { failed("unsupported shader binding metadata"); return NULL; }
            [table appendBytes:&b length:sizeof b];
        }
        s.bindings=table; s->table=s.bindings.bytes; s->bindingCount=s.bindings.length/sizeof(x2_binding);
        if (bare) return (void *)CFBridgingRetain(s);
        if (metalURL) {
            NSString *source=[NSString stringWithContentsOfURL:metalURL encoding:NSUTF8StringEncoding error:&error];
            if (source) s.library=[g_device newLibraryWithSource:source options:nil error:&error];
        } else if (url) s.library = [g_device newLibraryWithURL:url error:&error];
        else if (stage!=14 && is_source(packedLibrary)) { s.uncompiled=YES; return (void *)CFBridgingRetain(s); }
        else s.library = entry_library(packedLibrary,key,&error);
        if (!s.library) { failed(error.localizedDescription.UTF8String ?: "could not load metallib"); return NULL; }
        if (!shader_functions(s,stage)) return NULL;
        if (stage == 14) {
            /* Metal takes the D3D [numthreads] size from the host at dispatch. */
            NSArray *tg=interface[@"threadgroup"];
            if (![tg isKindOfClass:NSArray.class] || tg.count!=3) { failed("compute shader metadata has no threadgroup size"); return NULL; }
            s.threadgroup=MTLSizeMake([tg[0] unsignedIntegerValue],[tg[1] unsignedIntegerValue],[tg[2] unsignedIntegerValue]);
            pso_init();
            MTLComputePipelineDescriptor *cd=[MTLComputePipelineDescriptor new];
            cd.computeFunction=s.function;
            if (g_pso_archive) cd.binaryArchives=@[g_pso_archive];
            uint64_t t0=now_ns();
            s.computePipeline=[g_device newComputePipelineStateWithDescriptor:cd options:MTLPipelineOptionNone reflection:nil error:&error];
            g_pso_ns+=now_ns()-t0; g_pso_count++;
            if (s.computePipeline && g_pso_harvest && [g_pso_harvest addComputePipelineFunctionsWithDescriptor:cd error:nil]) g_pso_harvested++;
            if (!s.computePipeline) { failed(error.localizedDescription.UTF8String ?: "compute pipeline creation failed"); return NULL; }
            if (s.threadgroup.width*s.threadgroup.height*s.threadgroup.depth>s.computePipeline.maxTotalThreadsPerThreadgroup) {
                failed("compute threadgroup exceeds the device limit"); return NULL;
            }
            return (void *)CFBridgingRetain(s);
        }
        return (void *)CFBridgingRetain(s);
    }
}
/* DXGI_FORMAT values used by D3D11 input layouts.  Scaleform UI meshes use
 * 16-bit signed and unorm components (14/38/35), which the first bring-up
 * mapping missed and therefore dropped their draws. */
static MTLVertexFormat vertex_format(uint32_t format)
{
    switch (format) {
    case 2:return MTLVertexFormatFloat4;
    case 3:return MTLVertexFormatUInt4;
    case 4:return MTLVertexFormatInt4;
    case 6:return MTLVertexFormatFloat3;
    case 7:return MTLVertexFormatUInt3;
    case 8:return MTLVertexFormatInt3;
    case 10:return MTLVertexFormatHalf4;
    case 11:return MTLVertexFormatUShort4Normalized;
    case 12:return MTLVertexFormatUShort4;
    case 13:return MTLVertexFormatShort4Normalized;
    case 14:return MTLVertexFormatShort4;
    case 16:return MTLVertexFormatFloat2;
    case 17:return MTLVertexFormatUInt2;
    case 18:return MTLVertexFormatInt2;
    case 24:return MTLVertexFormatUInt1010102Normalized;
    case 26:return MTLVertexFormatFloatRG11B10;
    case 28:case 29:return MTLVertexFormatUChar4Normalized;
    case 30:return MTLVertexFormatUChar4;
    case 31:return MTLVertexFormatChar4Normalized;
    case 32:return MTLVertexFormatChar4;
    case 34:return MTLVertexFormatHalf2;
    case 35:return MTLVertexFormatUShort2Normalized;
    case 36:return MTLVertexFormatUShort2;
    case 37:return MTLVertexFormatShort2Normalized;
    case 38:return MTLVertexFormatShort2;
    case 41:return MTLVertexFormatFloat;
    case 42:return MTLVertexFormatUInt;
    case 43:return MTLVertexFormatInt;
    case 49:return MTLVertexFormatUChar2Normalized;
    case 50:return MTLVertexFormatUChar2;
    case 51:return MTLVertexFormatChar2Normalized;
    case 52:return MTLVertexFormatChar2;
    /* 53 R16_TYPELESS, 55 D16_UNORM and 60 R8_TYPELESS are not input-assembler
     * formats; the single-channel 16/8-bit formats start at 56 and 61. */
    case 54:return MTLVertexFormatHalf;
    case 56:return MTLVertexFormatUShortNormalized;
    case 57:return MTLVertexFormatUShort;
    case 58:return MTLVertexFormatShortNormalized;
    case 59:return MTLVertexFormatShort;
    case 61:return MTLVertexFormatUCharNormalized;
    case 62:return MTLVertexFormatUChar;
    case 63:return MTLVertexFormatCharNormalized;
    case 64:return MTLVertexFormatChar;
    case 87:case 88:case 91:case 93:return MTLVertexFormatUChar4Normalized_BGRA;
    default:return MTLVertexFormatInvalid;
    }
}
static unsigned vertex_bytes(uint32_t format)
{
    switch (format) {
    case 2:case 3:case 4:return 16;
    case 6:case 7:case 8:return 12;
    case 10:case 11:case 12:case 13:case 14:case 16:case 17:case 18:return 8;
    case 49:case 50:case 51:case 52:case 54:case 56:case 57:case 58:case 59:return 2;
    case 61:case 62:case 63:case 64:return 1;
    default:return 4;
    }
}
static void *create_layout(const void *dxbc, size_t length, const x2_gpu_input_element *elements, uint32_t count)
{
    @autoreleasepool {
        x2_dxbc_input inputs[32]; uint32_t n=0;
        const char *error=x2_dxbc_inputs(dxbc,length,inputs,32,&n);
        if (error) { failed(error); return NULL; }
        NSMutableArray *attributes=[NSMutableArray array];
        for (uint32_t index=0;index<n;index++) {
            NSString *semantic=[NSString stringWithUTF8String:inputs[index].semantic];
            if (!semantic) { failed("invalid DXBC input semantic encoding"); return NULL; }
            NSDictionary *input=@{@"semantic":semantic,
                @"index":@(inputs[index].index),@"attribute":@(inputs[index].attribute)};
            const x2_gpu_input_element *e=NULL;
            for (uint32_t i=0;i<count;i++) {
                NSString *name=[NSString stringWithUTF8String:elements[i].semantic];
                if (name && [name caseInsensitiveCompare:input[@"semantic"]]==NSOrderedSame && elements[i].index==[input[@"index"] unsignedIntValue]) {
                    if (e) { failed("duplicate vertex input semantic"); return NULL; } e=elements+i;
                }
            }
            /* D3D11 supplies zero for inputs the layout omits; the MSL only
             * declares attributes the shader actually consumes. */
            if (!e) continue;
            if (e->input_class>1 || (!e->input_class && e->step_rate) || e->slot>=32 || vertex_format(e->format)==MTLVertexFormatInvalid) {
                snprintf(g_error,sizeof g_error,"unsupported vertex input: format=%u slot=%u class=%u rate=%u",e->format,e->slot,e->input_class,e->step_rate); return NULL;
            }
            for (NSDictionary *prior in attributes) if ([prior[@"slot"] unsignedIntValue]==e->slot &&
                ([prior[@"class"] unsignedIntValue]!=e->input_class || [prior[@"rate"] unsignedIntValue]!=e->step_rate)) {
                failed("input slot has inconsistent instance classification or rate"); return NULL;
            }
            [attributes addObject:@{@"attribute":input[@"attribute"],@"semantic":input[@"semantic"],@"index":input[@"index"],
                @"slot":@(e->slot),@"format":@(e->format),@"offset":@(e->offset),@"class":@(e->input_class),@"rate":@(e->step_rate)}];
        }
        X2MetalLayout *layout=[X2MetalLayout new]; layout.elements=attributes; layout.serial=++g_object_serial;
        for (NSDictionary *e in attributes) layout.slotMask|=1u<<[e[@"slot"] unsignedIntValue];
        return (void *)CFBridgingRetain(layout);
    }
}
static MTLSamplerAddressMode address_mode(uint32_t mode)
{
    switch (mode) {
    case 1:return MTLSamplerAddressModeRepeat;
    case 2:return MTLSamplerAddressModeMirrorRepeat;
    case 3:return MTLSamplerAddressModeClampToEdge;
    default:return (MTLSamplerAddressMode)-1;
    }
}
static void *create_sampler(const x2_gpu_sampler_desc *d)
{
    @autoreleasepool {
        /* Be permissive: the game uses extended filter combinations for some
         * post effects.  Unknown bits are ignored and unknown address modes
         * clamp; a working sampler is always better than a null state during
         * bring-up (draws are skipped anyway until the shader pack exists). */
        BOOL comparison=(d->filter&0x80)!=0;
        MTLSamplerAddressMode au=address_mode(d->address_u), av=address_mode(d->address_v), aw=address_mode(d->address_w);
        if (au==(MTLSamplerAddressMode)-1) au=MTLSamplerAddressModeClampToEdge;
        if (av==(MTLSamplerAddressMode)-1) av=MTLSamplerAddressModeClampToEdge;
        if (aw==(MTLSamplerAddressMode)-1) aw=MTLSamplerAddressModeClampToEdge;
        MTLSamplerDescriptor *desc=[MTLSamplerDescriptor new];
        desc.minFilter=(d->filter&0x10)?MTLSamplerMinMagFilterLinear:MTLSamplerMinMagFilterNearest;
        desc.magFilter=(d->filter&4)?MTLSamplerMinMagFilterLinear:MTLSamplerMinMagFilterNearest;
        desc.mipFilter=(d->filter&1)?MTLSamplerMipFilterLinear:MTLSamplerMipFilterNearest;
        desc.maxAnisotropy=(d->filter&0x40)?MAX((NSUInteger)1,d->anisotropy):1;
        desc.compareFunction=comparison&&d->comparison>=1&&d->comparison<=8
            ?(MTLCompareFunction)(d->comparison-1):MTLCompareFunctionNever;
        desc.sAddressMode=au; desc.tAddressMode=av; desc.rAddressMode=aw;
        desc.lodMinClamp=d->min_lod; desc.lodMaxClamp=d->max_lod;
        X2MetalSampler *s=[X2MetalSampler new]; s.sampler=[g_device newSamplerStateWithDescriptor:desc];
        if (!s.sampler) { failed("Metal sampler creation failed"); return NULL; }
        return (void *)CFBridgingRetain(s);
    }
}
/* D3D11 defines every read through a null SRV as zero in all components,
 * alpha included. Metal needs a texture of the declared type, so a cleared
 * RGBA texture of the matching dimension and component type stands in. */
static id<MTLTexture> null_texture(uint32_t dimension, uint8_t sampled)
{
    NSNumber *key=@(dimension*4+sampled);
    id<MTLTexture> cached=g_null_textures[key]; if (cached) return cached;
    MTLTextureDescriptor *td=[MTLTextureDescriptor new]; NSUInteger slices=1;
    switch (dimension) {
    case 2:td.textureType=MTLTextureType1D; break; case 3:td.textureType=MTLTextureType1DArray; break;
    case 4:td.textureType=MTLTextureType2D; break; case 5:td.textureType=MTLTextureType2DArray; break;
    case 8:td.textureType=MTLTextureType3D; break;
    case 9:td.textureType=MTLTextureTypeCube; slices=6; break; case 10:td.textureType=MTLTextureTypeCubeArray; slices=6; break;
    default:failed("null SRV of a multisampled dimension is not implemented"); return nil;
    }
    if (sampled==X2_SAMPLED_FLOAT) td.pixelFormat=MTLPixelFormatRGBA8Unorm;
    else if (sampled==X2_SAMPLED_UINT) td.pixelFormat=MTLPixelFormatRGBA8Uint;
    else if (sampled==X2_SAMPLED_INT) td.pixelFormat=MTLPixelFormatRGBA8Sint;
    else { failed("shader texture component metadata is missing; rebuild shaders"); return nil; }
    td.width=td.height=td.depth=1; td.usage=MTLTextureUsageShaderRead; td.storageMode=MTLStorageModeShared;
    id<MTLTexture> texture=[g_device newTextureWithDescriptor:td];
    if (!texture) { failed("null SRV texture allocation failed"); return nil; }
    static const uint8_t zero[4];
    for (NSUInteger slice=0;slice<slices;slice++)
        [texture replaceRegion:MTLRegionMake3D(0,0,0,1,1,1) mipmapLevel:0 slice:slice withBytes:zero bytesPerRow:4 bytesPerImage:4];
    g_null_textures[key]=texture; return texture;
}
/* A D3D11 read through a null buffer SRV returns zero. Metal needs a texture
 * buffer of the declared component type; one cleared texel suffices because
 * out-of-range reads clamp or return zero. */
static id<MTLTexture> null_buffer_texture(uint8_t sampled)
{
    NSNumber *key=@(sampled);
    id<MTLTexture> cached=g_null_buffers[key]; if (cached) return cached;
    MTLPixelFormat format=sampled==X2_SAMPLED_UINT?MTLPixelFormatR32Uint:
                          sampled==X2_SAMPLED_INT?MTLPixelFormatR32Sint:MTLPixelFormatR32Float;
    MTLTextureDescriptor *td=[MTLTextureDescriptor new];
    td.textureType=MTLTextureTypeTextureBuffer; td.pixelFormat=format;
    td.width=1; td.height=1; td.depth=1; td.usage=MTLTextureUsageShaderRead;
    td.storageMode=MTLStorageModeShared;
    id<MTLBuffer> zero=[g_device newBufferWithLength:16 options:MTLResourceStorageModeShared];
    if (!zero) { failed("null buffer SRV allocation failed"); return nil; }
    memset(zero.contents,0,16);
    /* A texture buffer's bytesPerRow is its width times the texel size. */
    id<MTLTexture> texture=[zero newTextureWithDescriptor:td offset:0 bytesPerRow:4];
    if (!texture) { failed("null buffer SRV texture allocation failed"); return nil; }
    g_null_buffers[key]=texture; return texture;
}
/* Structured and raw SRVs are exposed to SPIR-V as R32 texel buffers. The
 * D3D view's FirstElement is in elements; the shader addresses bytes relative
 * to that base, so the texel buffer starts at FirstElement * stride. Views
 * share the MTLBuffer storage and are cached per resource. */
static id<MTLTexture> buffer_texture_for_view(X2MetalResource *r, const x2_gpu_texture_view *view, uint8_t sampled)
{
    if (!r.buffer) { failed("buffer SRV resource has no Metal storage"); return nil; }
    uint32_t stride=r.desc.stride?r.desc.stride:4;
    if (stride&3u) { failed("structured buffer stride is not four-byte aligned"); return nil; }
    NSUInteger offset=(NSUInteger)view->first_mip*stride;
    if (offset>r.buffer.length) { failed("buffer SRV first element exceeds the buffer"); return nil; }
    NSUInteger texels=(r.buffer.length-offset)/4;
    if (texels>UINT32_MAX) texels=UINT32_MAX;
    if (!texels) { failed("empty buffer SRV"); return nil; }
    MTLPixelFormat format=sampled==X2_SAMPLED_UINT?MTLPixelFormatR32Uint:
                          sampled==X2_SAMPLED_INT?MTLPixelFormatR32Sint:MTLPixelFormatR32Float;
    /* Integer key: offset, format (< 256), sampled type (< 4); bit 11 marks UAVs. */
    uint64_t packed=(uint64_t)offset<<12 | (uint64_t)format<<2 | sampled;
    if (r->bufTexture && r->bufTexKey==packed) return r->bufTexture;
    NSNumber *key=@(packed);
    if (!r.bufferTextures) r.bufferTextures=[NSMutableDictionary dictionary];
    id<MTLTexture> cached=r.bufferTextures[key];
    if (cached) { r->bufTexKey=packed; r->bufTexture=cached; return cached; }
    /* Metal validates texture buffers with an assertion, not an error return:
     * the offset must meet the device's alignment for the format, and
     * bytesPerRow must be the whole row (width x 4 bytes for R32). */
    NSUInteger align=[g_device minimumTextureBufferAlignmentForPixelFormat:format];
    if (align && offset%align) { failed("buffer SRV first element is not aligned for a Metal texture buffer"); return nil; }
    MTLTextureDescriptor *td=[MTLTextureDescriptor new];
    td.textureType=MTLTextureTypeTextureBuffer; td.pixelFormat=format;
    td.width=texels; td.height=1; td.depth=1; td.usage=MTLTextureUsageShaderRead;
    td.storageMode=r.buffer.storageMode;
    id<MTLTexture> texture=[r.buffer newTextureWithDescriptor:td offset:offset bytesPerRow:texels*4];
    if (!texture) { failed("buffer texture view creation failed"); return nil; }
    r.bufferTextures[key]=texture; r->bufTexKey=packed; r->bufTexture=texture; return texture;
}
static void trace_substitute(X2MetalShader *shader, BOOL vertex, const char *kind, uint32_t slot, const char *detail)
{
    X2_ENV_ONCE(trace, "X2_GFX_TRACE");
    if (!trace) return;
    NSArray *key=@[shader.key,@(vertex),@(kind),@(slot)];
    if ([g_null_traced containsObject:key]) return;
    [g_null_traced addObject:key];
    fprintf(stderr,"x2 Metal: %s shader=%s %s slot=%u %s\n",kind,shader.key.UTF8String,vertex?"vs":"ps",slot,detail);
}
static const char *stage_name(int which) { 
    static const char *const names[X2_STAGES]={"ps","vs","cs","vs (mesh)","hs","ds/gs"}; return names[which];
}
/* True when the render-stage slot already holds the object (g_rc); records it
 * otherwise.  Compute encoders and slots outside the cache always bind. */
static inline BOOL rc_same(const void **slots, NSUInteger count, __unsafe_unretained id encoder, int which, NSUInteger index, const void *object)
{
    if (which==X2_STAGE_COMPUTE || encoder!=g_render || index>=count) return NO;
    if (slots[index]==object) { g_rc_skips++; return YES; }
    slots[index]=object; g_rc_sets++; return NO;
}
/* The bindings of the draw being encoded.  bind_stage without an encoder
 * resolves and validates every slot of a render stage into this list; once
 * the pass is open, bind_resolved sets them, so each draw resolves its
 * bindings once.  Buffers are kept as their resource and read when they are
 * set: resolving a later slot may move a constant buffer to larger storage
 * (grow_constants).  Textures and samplers are held by the resource's view
 * caches and by the sampler objects, which live as long as the draw. */
typedef struct {
    uint8_t kind, which; uint32_t index;      /* kind: X2_BIND_CBV, X2_BIND_SRV, X2_BIND_SRV_RAW or X2_BIND_SAMPLER */
    uint32_t offset;                          /* X2_BIND_SRV_RAW */
    __unsafe_unretained X2MetalResource *resource;
    __unsafe_unretained id object;
} x2_bound;
static x2_bound g_bound[4*(14+128+16)];
static unsigned g_bound_n;
static void note_bound(int kind, int which, NSUInteger index, __unsafe_unretained X2MetalResource *resource, __unsafe_unretained id object)
{
    if (which==X2_STAGE_COMPUTE || g_bound_n>=sizeof g_bound/sizeof *g_bound) return;
    g_bound[g_bound_n++]=(x2_bound){(uint8_t)kind,(uint8_t)which,(uint32_t)index,0,resource,object};
}
static void stage_buffer(__unsafe_unretained id encoder, int which, __unsafe_unretained id<MTLBuffer> buffer, NSUInteger offset, NSUInteger index)
{
    if (!encoder) return;
    int table=rc_table(which);
    if (table==2 && which!=X2_STAGE_COMPUTE) index+=g_mesh_base[which-X2_STAGE_MESH_VS][0];
    if (which!=X2_STAGE_COMPUTE && encoder==g_render && index<RC_BUFFERS) {
        BOOL same=g_rc.buffers[table][index]==(__bridge const void *)buffer;
        if (same && g_rc.offsets[table][index]==offset) { g_rc_skips++; return; }
        g_rc.buffers[table][index]=(__bridge const void *)buffer; g_rc.offsets[table][index]=offset;
        if (same) {      /* constants in one chunk: only the offset moves */
            g_rc_offsets++;
            if (which==X2_STAGE_VERTEX) [(id<MTLRenderCommandEncoder>)encoder setVertexBufferOffset:offset atIndex:index];
            else if (table==2) [(id<MTLRenderCommandEncoder>)encoder setMeshBufferOffset:offset atIndex:index];
            else [(id<MTLRenderCommandEncoder>)encoder setFragmentBufferOffset:offset atIndex:index];
            return;
        }
        g_rc_sets++;
    }
    if (which==X2_STAGE_COMPUTE) [(id<MTLComputeCommandEncoder>)encoder setBuffer:buffer offset:offset atIndex:index];
    else if (which==X2_STAGE_VERTEX) [(id<MTLRenderCommandEncoder>)encoder setVertexBuffer:buffer offset:offset atIndex:index];
    else if (table==2) [(id<MTLRenderCommandEncoder>)encoder setMeshBuffer:buffer offset:offset atIndex:index];
    else [(id<MTLRenderCommandEncoder>)encoder setFragmentBuffer:buffer offset:offset atIndex:index];
}
/* The x2_sizes of a shader's raw buffers, set by value; the render stages set
 * them again only when they changed or something else took the slot. */
static const char g_sizes_tag;
static uint32_t g_raw_sizes[X2_STAGES][X2_RAW_BUFFERS], g_raw_count[X2_STAGES], g_raw_slot[X2_STAGES];     /* per X2_STAGE_*, by bind_stage */
static void stage_sizes(__unsafe_unretained id encoder, int which)
{
    uint32_t n=g_raw_count[which], slot=g_raw_slot[which]; const uint32_t *sizes=g_raw_sizes[which];
    if (!n || !encoder) return;
    if (which==X2_STAGE_COMPUTE) { [(id<MTLComputeCommandEncoder>)encoder setBytes:sizes length:n*4 atIndex:slot]; return; }
    if (which>=X2_STAGE_MESH_VS) {
        slot+=g_mesh_base[which-X2_STAGE_MESH_VS][0];
        [(id<MTLRenderCommandEncoder>)encoder setMeshBytes:sizes length:n*4 atIndex:slot];
        if (slot<RC_BUFFERS) g_rc.buffers[2][slot]=NULL;
        return;
    }
    if (g_rc.buffers[which][slot]==&g_sizes_tag && !memcmp(g_rc.sizes[which],sizes,n*4)) { g_rc_skips++; return; }
    if (which==X2_STAGE_VERTEX) [(id<MTLRenderCommandEncoder>)encoder setVertexBytes:sizes length:n*4 atIndex:slot];
    else [(id<MTLRenderCommandEncoder>)encoder setFragmentBytes:sizes length:n*4 atIndex:slot];
    g_rc.buffers[which][slot]=&g_sizes_tag; memcpy(g_rc.sizes[which],sizes,n*4); g_rc_sets++;
}
/* Binds a constant buffer's contents: a range of a chunk or its own memory. */
static void stage_constants(__unsafe_unretained id encoder, int which, __unsafe_unretained X2MetalResource *r, NSUInteger index)
{
    x2_chunk *k=r->chunk;
    if (k) {
        atomic_store_explicit(&k->serial,g_serial,memory_order_relaxed);
        stage_buffer(encoder,which,(__bridge id<MTLBuffer>)k->buffer,r->chunkOffset,index);
    } else {
        r.useSerial=g_serial;
        __unsafe_unretained id<MTLBuffer> buffer=r->_buffer;
        stage_buffer(encoder,which,buffer,0,index);
    }
}
static void stage_texture(__unsafe_unretained id encoder, int which, __unsafe_unretained id<MTLTexture> texture, NSUInteger index)
{
    if (!encoder) { note_bound(X2_BIND_SRV,which,index,nil,texture); return; }
    if (which>=X2_STAGE_MESH_VS) index+=g_mesh_base[which-X2_STAGE_MESH_VS][1];
    if (rc_same(g_rc.textures[rc_table(which)],RC_TEXTURES,encoder,which,index,(__bridge const void *)texture)) return;
    live_read(texture);
    if (which==X2_STAGE_COMPUTE) [(id<MTLComputeCommandEncoder>)encoder setTexture:texture atIndex:index];
    else if (which==X2_STAGE_VERTEX) [(id<MTLRenderCommandEncoder>)encoder setVertexTexture:texture atIndex:index];
    else if (which>=X2_STAGE_MESH_VS) [(id<MTLRenderCommandEncoder>)encoder setMeshTexture:texture atIndex:index];
    else [(id<MTLRenderCommandEncoder>)encoder setFragmentTexture:texture atIndex:index];
}
static void stage_sampler(__unsafe_unretained id encoder, int which, __unsafe_unretained id<MTLSamplerState> sampler, NSUInteger index)
{
    if (!encoder) { note_bound(X2_BIND_SAMPLER,which,index,nil,sampler); return; }
    if (which>=X2_STAGE_MESH_VS) index+=g_mesh_base[which-X2_STAGE_MESH_VS][2];
    if (rc_same(g_rc.samplers[rc_table(which)],RC_SAMPLERS,encoder,which,index,(__bridge const void *)sampler)) return;
    if (which==X2_STAGE_COMPUTE) [(id<MTLComputeCommandEncoder>)encoder setSamplerState:sampler atIndex:index];
    else if (which==X2_STAGE_VERTEX) [(id<MTLRenderCommandEncoder>)encoder setVertexSamplerState:sampler atIndex:index];
    else if (which>=X2_STAGE_MESH_VS) [(id<MTLRenderCommandEncoder>)encoder setMeshSamplerState:sampler atIndex:index];
    else [(id<MTLRenderCommandEncoder>)encoder setFragmentSamplerState:sampler atIndex:index];
}
static int bind_uav(id encoder, X2MetalShader *shader, const x2_binding *binding, const x2_gpu_texture_view *uavs);
static int bind_stage(__unsafe_unretained id encoder, __unsafe_unretained X2MetalShader *shader, const x2_gpu_stage *stage, int which, const x2_gpu_texture_view *uavs)
{
    BOOL vertex=which==X2_STAGE_VERTEX;
    g_raw_count[which]=shader->rawCount; g_raw_slot[which]=shader->sizesSlot;
    const x2_binding *table=shader->table; NSUInteger bindings=shader->bindingCount;
    /* X2_DUMP_CB=<shader key prefix>: print each matching shader's constant
     * buffers once (first 16 float4), to read game constants. */
    X2_ENV_ONCE(dump_cb, "X2_DUMP_CB");
    for (NSUInteger index=0;index<bindings;index++) {
        const x2_binding *binding=table+index; uint32_t slot=binding->slot, metal=binding->metal;
        if (binding->kind==X2_BIND_CBV) {
            /* Unretained: the D3D layer holds every bound resource for the
             * draw, and the buffer is the resource's own, the zero buffer or
             * grow_constants' (held by the resource).  Retain/release pairs
             * here were ~4% of the render thread (host sampling). */
            __unsafe_unretained X2MetalResource *r=(__bridge X2MetalResource *)stage->constant_buffers[slot];
            NSUInteger need=binding->size;
            if (r && r->chunk && r->chunkLength>=need && !dump_cb) {
                if (encoder) stage_constants(encoder,which,r,metal);
                else note_bound(X2_BIND_CBV,which,metal,r,nil);
                continue;
            }
            if (r && dump_cb && !own_memory(r)) return 0;
            __unsafe_unretained id<MTLBuffer> buffer=nil; NSUInteger length=0;
            if (r) { buffer=r->_buffer; length=r->chunk?r->chunkLength:r->bufferLength; }
            char detail[64]=""; if (!r || length<need) snprintf(detail,sizeof detail,"declared=%lu bound=%lu",(unsigned long)need,(unsigned long)length);
            if (!r) {
                /* D3D11 reads a null constant buffer as zero. */
                if (need>g_zero_constants.length) return failed("constant buffer declaration exceeds the D3D11 limit");
                buffer=g_zero_constants; trace_substitute(shader,vertex,"null CBV",slot,detail);
            } else if (!buffer) {
                snprintf(g_error,sizeof g_error,"constant buffer slot holds a texture: shader=%s %s slot=%u",
                         shader.key.UTF8String,stage_name(which),slot); return 0;
            } else if (length<need) {
                if (need>g_zero_constants.length) return failed("constant buffer declaration exceeds the D3D11 limit");
                buffer=grow_constants(r,need); if (!buffer) return 0;
                atomic_fetch_add(&g_cb_grown,1);
                trace_substitute(shader,vertex,"short CBV",slot,detail);
            }
            if (dump_cb && *dump_cb && buffer.storageMode==MTLStorageModeShared &&
                !strncmp(shader.key.UTF8String,dump_cb,strlen(dump_cb))) {
                static NSMutableSet *dumped; if (!dumped) dumped=[NSMutableSet set];
                NSString *tag=[NSString stringWithFormat:@"%@/%d/%u",shader.key,which,slot];
                if (![dumped containsObject:tag]) {
                    [dumped addObject:tag];
                    const float *f=(const float *)buffer.contents;
                    NSUInteger n=need/16<16?need/16:16;
                    for (NSUInteger k=0;k<n;k++)
                        fprintf(stderr,"x2 Metal: cb %.10s %s slot %u [%lu] %g %g %g %g\n",shader.key.UTF8String,
                                stage_name(which),slot,(unsigned long)k,f[4*k],f[4*k+1],f[4*k+2],f[4*k+3]);
                }
            }
            if (encoder) { if (r) stage_constants(encoder,which,r,metal); else stage_buffer(encoder,which,buffer,0,metal); }
            else note_bound(X2_BIND_CBV,which,metal,r,r?nil:buffer);
        } else if (binding->kind==X2_BIND_SRV) {
            x2_gpu_texture_view view=slot<stage->texture_count?stage->textures[slot]:(x2_gpu_texture_view){0}; __unsafe_unretained X2MetalResource *r=(__bridge X2MetalResource *)view.resource;
            BOOL depthTexture=binding->depth; uint32_t expected=binding->dimension;
            if (r && r->clears && !settle(r)) return 0;     /* only when resolving, before the encoder opens */
            if (!r) {
                if (depthTexture) {
                    snprintf(g_error,sizeof g_error,"null comparison SRV is not implemented: shader=%s %s slot=%u",
                             shader.key.UTF8String,stage_name(which),slot); return 0;
                }
                id<MTLTexture> zero=null_texture(expected,binding->sampled); if (!zero) return 0;
                char detail[64]; snprintf(detail,sizeof detail,"dimension=%u sampled=%s",expected,k_sampled_names[binding->sampled]);
                trace_substitute(shader,vertex,"null SRV",slot,detail);
                stage_texture(encoder,which,zero,metal);
                continue;
            }
            if (!depthTexture && r->fastTexture && r->fastExpected==expected && !memcmp(&r->fastView,&view,sizeof view)) {
                __unsafe_unretained id<MTLTexture> fast=r->fastTexture;
                stage_texture(encoder,which,fast,metal);
                continue;
            }
            if (depthTexture && (!is_depth(r.texture) || (view.format!=21 && view.format!=41 && view.format!=46 && view.format!=56)))
                return failed("comparison sampling requires a supported depth SRV storage format");
            id<MTLTexture> storage=depthTexture?r.texture:texture_for_view(r,view.format);
            if (!storage && r.texture) return 0; /* the view helper recorded the cause */
            if (!storage) {
                snprintf(g_error,sizeof g_error,"SRV resource has no texture storage: shader=%s %s slot=%u view=%u format=%u resource kind=%u",
                         shader.key.UTF8String,stage_name(which),slot,view.dimension,view.format,r.desc.kind); return 0;
            }
            if (view.dimension!=expected || view.first_mip>=storage.mipmapLevelCount) {
                snprintf(g_error,sizeof g_error,"SRV does not match shader: shader=%s %s slot=%u declared=%u view=%u format=%u "
                         "mips=%u+%u resource kind=%u format=%u mips=%u array=%u samples=%u",shader.key.UTF8String,stage_name(which),slot,
                         expected,view.dimension,view.format,view.first_mip,view.mip_count,r.desc.kind,r.desc.format,r.desc.mips,
                         r.desc.array,r.desc.samples); return 0;
            }
            MTLTextureType type;
            switch (view.dimension) {
            case 2:type=MTLTextureType1D; break; case 3:type=MTLTextureType1DArray; break;
            case 4:type=MTLTextureType2D; break; case 5:type=MTLTextureType2DArray; break;
            case 6:type=MTLTextureType2DMultisample; break; case 7:type=MTLTextureType2DMultisampleArray; break;
            case 8:type=MTLTextureType3D; break; case 9:type=MTLTextureTypeCube; break; case 10:type=MTLTextureTypeCubeArray; break;
            default:return failed("unsupported shader resource view dimension");
            }
            NSUInteger count=MIN(view.mip_count,storage.mipmapLevelCount-view.first_mip);
            if (!count) return failed("empty SRV mip range");
            NSUInteger slices=r.desc.kind==4?1:r.desc.array;
            if (!view.slice_count || view.first_slice>slices || view.slice_count>slices-view.first_slice) return failed("SRV slice range out of bounds");
            MTLPixelFormat format=(depthTexture || is_depth(storage))?storage.pixelFormat:pixel_format(r.bcFallback?x2_bc_decoded_format(view.format):view.format);
            /* Views are cached on the resource by storage object and range. */
            uint64_t view_key[8]={(uint64_t)(uintptr_t)(__bridge const void *)storage,format,type,view.first_mip,count,
                                  view.first_slice,view.slice_count,view.format==22 || view.format==47};
            id<MTLTexture> texture=nil;
            if (r.lastSrvTexture && !memcmp(r->lastSrvKey,view_key,sizeof view_key)) texture=r.lastSrvTexture;
            NSData *cache_key=texture?nil:[NSData dataWithBytes:view_key length:sizeof view_key];
            if (!texture) texture=r.srvViews[cache_key];
            if (!texture) {
                if (type==storage.textureType && format==storage.pixelFormat && !view.first_mip && count==storage.mipmapLevelCount &&
                    !view.first_slice && view.slice_count==slices) texture=storage;
                else if (view_format_check(storage,format,"srv"),1) texture=[storage newTextureViewWithPixelFormat:format textureType:type
                    levels:NSMakeRange(view.first_mip,count) slices:NSMakeRange(view.first_slice,view.slice_count)];
                if (view_key[7] && texture) texture=[texture newTextureViewWithPixelFormat:format textureType:type
                    levels:NSMakeRange(0,count) slices:NSMakeRange(0,view.slice_count)
                    swizzle:MTLTextureSwizzleChannelsMake(MTLTextureSwizzleZero,MTLTextureSwizzleRed,MTLTextureSwizzleZero,MTLTextureSwizzleOne)];
                if (!texture) return failed("Metal SRV texture view creation failed");
                if (!r.srvViews) r.srvViews=[NSMutableDictionary dictionary];
                r.srvViews[cache_key]=texture;
            }
            if (r.lastSrvTexture!=texture) { memcpy(r->lastSrvKey,view_key,sizeof view_key); r.lastSrvTexture=texture; }
            /* texture_for_view returned the resource's own texture: the view
             * depends only on the inputs compared by the fast path above. */
            if (!depthTexture && !r.bcFallback && storage==r.texture && !is_depth(storage)) {
                r->fastView=view; r->fastExpected=expected; r->fastTexture=texture;
            }
            stage_texture(encoder,which,texture,metal);
        } else if (binding->kind==X2_BIND_SRV_RAW) {
            const x2_gpu_texture_view *view=slot<stage->texture_count?&stage->textures[slot]:NULL;
            __unsafe_unretained X2MetalResource *r=view?(__bridge X2MetalResource *)view->resource:nil;
            __unsafe_unretained id<MTLBuffer> buffer=g_zero_constants;     /* a null SRV reads zero */
            uint32_t offset=0, words=1;
            if (r) {
                /* As buffer_texture_for_view: the view starts at FirstElement
                 * and its shader addresses are relative to that. */
                uint32_t stride=r->_desc.stride?r->_desc.stride:4;
                if (stride&3u) return failed("structured buffer stride is not four-byte aligned");
                uint64_t start=(uint64_t)view->first_mip*stride;
                if (!r->_buffer || start>r->bufferLength || start>UINT32_MAX) {
                    snprintf(g_error,sizeof g_error,"raw buffer SRV binding failed: shader=%s %s slot=%u stride=%u first=%u length=%lu",
                             shader.key.UTF8String,stage_name(which),slot,r->_desc.stride,view->first_mip,(unsigned long)r->bufferLength);
                    return 0;
                }
                uint64_t left=(r->bufferLength-start)/4;
                if (left) { buffer=r->_buffer; offset=(uint32_t)start; words=(uint32_t)MIN(left,UINT32_MAX); }
                else r=nil;
            } else trace_substitute(shader,vertex,"null raw buffer SRV",slot,"zero");
            g_raw_sizes[which][binding->size]=words;
            if (encoder) { if (r) r.useSerial=g_serial; stage_buffer(encoder,which,buffer,offset,metal); }
            else if (which!=X2_STAGE_COMPUTE) {
                note_bound(X2_BIND_SRV_RAW,which,metal,r,r?nil:buffer);
                g_bound[g_bound_n-1].offset=offset;
            }
        } else if (binding->kind==X2_BIND_SRV_BUFFER) {
            x2_gpu_texture_view view=slot<stage->texture_count?stage->textures[slot]:(x2_gpu_texture_view){0}; __unsafe_unretained X2MetalResource *r=(__bridge X2MetalResource *)view.resource;
            id<MTLTexture> texture;
            if (!r) {
                texture=null_buffer_texture(binding->sampled); if (!texture) return 0;
                char detail[48]; snprintf(detail,sizeof detail,"sampled=%s",k_sampled_names[binding->sampled]);
                trace_substitute(shader,vertex,"null buffer SRV",slot,detail);
            } else {
                texture=buffer_texture_for_view(r,&view,binding->sampled);
                if (!texture) {
                    snprintf(g_error,sizeof g_error,"buffer SRV binding failed: shader=%s %s slot=%u stride=%u first=%u length=%lu",
                             shader.key.UTF8String,stage_name(which),slot,r.desc.stride,view.first_mip,
                             (unsigned long)r.buffer.length);
                    return 0;
                }
                r.useSerial=g_serial;
            }
            if (encoder) stage_texture(encoder,which,texture,metal);
            else note_bound(X2_BIND_SRV,which,metal,r,texture);
        } else if (binding->kind==X2_BIND_UAV_TEXTURE || binding->kind==X2_BIND_UAV_BUFFER) {
            if (!uavs) return failed("UAV binding outside a compute dispatch");
            if (!bind_uav(encoder,shader,binding,uavs)) return 0;
        } else {
            /* Unretained, as for constant buffers above: the D3D layer holds
             * the bound sampler for the draw, and the sampler holds its state.
             * Strong locals here were a retain/release pair per sampler slot
             * per draw (the largest retain caller on the render thread). */
            __unsafe_unretained X2MetalSampler *s=(__bridge X2MetalSampler *)stage->samplers[slot];
            __unsafe_unretained id<MTLSamplerState> sampler=s?s->_sampler:nil;
            if (!sampler) { sampler=g_default_sampler; trace_substitute(shader,vertex,"null sampler",slot,"default state"); }
            stage_sampler(encoder,which,sampler,metal);
        }
    }
    stage_sizes(encoder,which);
    return 1;
}
/* Sets the bindings bind_stage resolved for this draw. */
static void bind_resolved(__unsafe_unretained id<MTLRenderCommandEncoder> encoder)
{
    for (unsigned i=0;i<g_bound_n;i++) {
        const x2_bound *b=&g_bound[i];
        if (b->kind==X2_BIND_CBV) {
            if (b->resource) stage_constants(encoder,b->which,b->resource,b->index);
            else stage_buffer(encoder,b->which,(id<MTLBuffer>)b->object,0,b->index);
        } else if (b->kind==X2_BIND_SRV_RAW) {
            __unsafe_unretained id<MTLBuffer> buffer=(id<MTLBuffer>)b->object;
            if (b->resource) { b->resource.useSerial=g_serial; buffer=b->resource->_buffer; }
            stage_buffer(encoder,b->which,buffer,b->offset,b->index);
        } else if (b->kind==X2_BIND_SRV) {
            if (b->resource) b->resource.useSerial=g_serial;
            stage_texture(encoder,b->which,(id<MTLTexture>)b->object,b->index);
        } else stage_sampler(encoder,b->which,(id<MTLSamplerState>)b->object,b->index);
    }
}
static id<MTLDepthStencilState> depth_state(const x2_gpu_draw *d, X2MetalResource *depth)
{
    x2_gpu_depth_desc desc=d->depth_state; desc.reserved=0;
    if (!desc.enable) { desc.comparison=8; desc.write_mask=0; }
    if (desc.comparison<1 || desc.comparison>8 || desc.write_mask>1) { failed("invalid depth state"); return nil; }
    if (d->depth_flags&1) desc.write_mask=0;
    if (!has_stencil(depth.texture)) desc.stencil_enable=0;
    if (d->depth_flags&2) desc.stencil_write_mask=0;
    /* Draws run under the backend lock; the memo needs no other lock. */
    static x2_gpu_depth_desc memo_desc[16]; static __strong id<MTLDepthStencilState> memo_state[16];
    unsigned slot=(desc.comparison*7u+desc.write_mask*3u+desc.stencil_enable*5u+desc.front.comparison+desc.stencil_write_mask)&15u;
    if (memo_state[slot] && !memcmp(&memo_desc[slot],&desc,sizeof desc)) return memo_state[slot];
    NSData *key=[NSData dataWithBytes:&desc length:sizeof desc];
    @synchronized(g_depth_states) {
        id<MTLDepthStencilState> state=g_depth_states[key];
        if (!state) {
            MTLDepthStencilDescriptor *sd=[MTLDepthStencilDescriptor new];
            sd.depthCompareFunction=desc.enable?(MTLCompareFunction)(desc.comparison-1):MTLCompareFunctionAlways;
            sd.depthWriteEnabled=desc.enable && desc.write_mask;
            if (desc.stencil_enable) {
                MTLStencilDescriptor *faces[2]; x2_gpu_stencil_face input[2]={desc.front,desc.back};
                for (unsigned i=0;i<2;i++) {
                    x2_gpu_stencil_face f=input[i];
                    if (f.comparison<1 || f.comparison>8 || f.fail<1 || f.fail>8 ||
                        f.depth_fail<1 || f.depth_fail>8 || f.pass<1 || f.pass>8) { failed("invalid stencil state"); return nil; }
                    faces[i]=[MTLStencilDescriptor new];
                    faces[i].stencilCompareFunction=(MTLCompareFunction)(f.comparison-1);
                    faces[i].stencilFailureOperation=(MTLStencilOperation)(f.fail-1);
                    faces[i].depthFailureOperation=(MTLStencilOperation)(f.depth_fail-1);
                    faces[i].depthStencilPassOperation=(MTLStencilOperation)(f.pass-1);
                    faces[i].readMask=desc.stencil_read_mask; faces[i].writeMask=desc.stencil_write_mask;
                }
                sd.frontFaceStencil=faces[0]; sd.backFaceStencil=faces[1];
            }
            state=[g_device newDepthStencilStateWithDescriptor:sd];
            if (!state) { failed("Metal depth/stencil state allocation failed"); return nil; }
            g_depth_states[key]=state;
        }
        memo_desc[slot]=desc; memo_state[slot]=state;
        return state;
    }
}
static int blend_factor(uint32_t value, BOOL alpha, MTLBlendFactor *out)
{
    switch (value) {
    case 1:*out=MTLBlendFactorZero; break; case 2:*out=MTLBlendFactorOne; break;
    case 3:*out=MTLBlendFactorSourceColor; break; case 4:*out=MTLBlendFactorOneMinusSourceColor; break;
    case 5:*out=MTLBlendFactorSourceAlpha; break; case 6:*out=MTLBlendFactorOneMinusSourceAlpha; break;
    case 7:*out=MTLBlendFactorDestinationAlpha; break; case 8:*out=MTLBlendFactorOneMinusDestinationAlpha; break;
    case 9:*out=MTLBlendFactorDestinationColor; break; case 10:*out=MTLBlendFactorOneMinusDestinationColor; break;
    case 11:*out=MTLBlendFactorSourceAlphaSaturated; break;
    case 14:*out=alpha?MTLBlendFactorBlendAlpha:MTLBlendFactorBlendColor; break;
    case 15:*out=alpha?MTLBlendFactorOneMinusBlendAlpha:MTLBlendFactorOneMinusBlendColor; break;
    case 16:*out=MTLBlendFactorSource1Color; break; case 17:*out=MTLBlendFactorOneMinusSource1Color; break;
    case 18:*out=MTLBlendFactorSource1Alpha; break; case 19:*out=MTLBlendFactorOneMinusSource1Alpha; break;
    default:return failed("dual-source or invalid blend factor requires shader output mapping");
    }
    return 1;
}
/* A shared fragment entry writes no color when D3D11 binds a NULL PS. */
static id<MTLFunction> depth_only_function(void)
{
    static id<MTLFunction> function;
    if (!function) function=[builtin_library() newFunctionWithName:@"x2_depth_only"];
    if (!function) failed("offline depth-only fragment entry is missing");
    return function;
}
/* tools/shader_pack.py (split_point_size) moves the point size out of main0
 * into a second entry; a library without one still writes it in main0. */
static id<MTLFunction> points_function(X2MetalShader *vs)
{
    if (!vs.pointsFunction) {
        BOOL split=[vs.library.functionNames containsObject:@"x2_points"];
        vs.pointsFunction=split?[vs.library newFunctionWithName:@"x2_points"]:vs.function;
    }
    return vs.pointsFunction;
}
/* ---- Pipelines compiled ahead of the draws that need them ----
 * The system keeps the GPU code of every pipeline an app compiled, but the
 * first draw that needs a new one waits for the compiler (10 to 150 ms each).
 * So every render pipeline is written down as one line of text, made only of
 * values that are the same in the next run: shader keys, entry names and Metal
 * enum values.  shaders/x2_pipelines.txt ships the lines collected in test
 * runs; Documents/x2_pipelines.txt gains the ones the device meets that are in
 * neither.  At startup background threads create all of them once, which
 * leaves their code in the system's cache.  X2_PSO_WARM=0 turns that off.
 *   r <vs key> <entry> <fragment library: key, "builtin" or -> <entry or ->
 *     <samples> <alpha to coverage> <depth format> <stencil format>
 *     { c<i>:<format>:<blend>:<src>:<dst>:<op>:<src a>:<dst a>:<op a>:<mask> }
 *     { a<attribute>:<format>:<offset>:<buffer> } { l<buffer>:<stride>:<step>:<rate> }
 *   m ... the same without a and l, for a mesh pipeline: the first key and entry
 *     are the mesh function's. */
static NSMutableSet<NSString *> *g_known_pipelines;      /* under its own lock */
static NSString *pipeline_file(void)
{
    return [NSSearchPathForDirectoriesInDomains(NSDocumentDirectory, NSUserDomainMask, YES).firstObject
            stringByAppendingPathComponent:@"x2_pipelines.txt"];
}
/* X2_PSO_CLEAR=1 (diagnostic): remove the system's cache of this app's GPU code
 * (it lives in the app's own container), so that the run is like a first one.
 * Must happen before the device exists. */
static void clear_metal_cache(void)
{
    const char *e=getenv("X2_PSO_CLEAR"); if (!e || e[0]!='1') return;
    NSFileManager *fm=NSFileManager.defaultManager; unsigned n=0;
    for (NSString *root in @[NSSearchPathForDirectoriesInDomains(NSCachesDirectory,NSUserDomainMask,YES).firstObject,NSTemporaryDirectory()]) {
        NSMutableArray<NSString *> *found=[NSMutableArray array];
        for (NSString *name in [fm enumeratorAtPath:root])
            if ([name.lastPathComponent hasPrefix:@"com.apple.metal"]) [found addObject:[root stringByAppendingPathComponent:name]];
        for (NSString *path in found) if ([fm removeItemAtPath:path error:NULL]) { n++; fprintf(stderr,"x2 Metal: removed %s\n",path.lastPathComponent.UTF8String); }
    }
    fprintf(stderr,"x2 Metal: system pipeline cache cleared, %u entries\n",n);
}
/* Of a mesh pipeline, `p` has everything but the mesh function and the color targets. */
static NSString *pipeline_line(MTLRenderPipelineDescriptor *p, MTLMeshRenderPipelineDescriptor *mesh, NSString *vs, NSString *fragment)
{
    NSMutableString *line=[NSMutableString stringWithFormat:@"%s %@ %@ %@ %@ %lu %d %lu %lu",mesh?"m":"r",vs,
        mesh?mesh.meshFunction.name:p.vertexFunction.name,
        p.fragmentFunction?fragment:@"-",p.fragmentFunction?p.fragmentFunction.name:@"-",(unsigned long)p.rasterSampleCount,
        (int)p.alphaToCoverageEnabled,(unsigned long)p.depthAttachmentPixelFormat,(unsigned long)p.stencilAttachmentPixelFormat];
    for (unsigned i=0;i<8;i++) {
        MTLRenderPipelineColorAttachmentDescriptor *c=(mesh?mesh.colorAttachments:p.colorAttachments)[i];
        if (c.pixelFormat==MTLPixelFormatInvalid) continue;
        [line appendFormat:@" c%u:%lu:%d:%lu:%lu:%lu:%lu:%lu:%lu:%lu",i,(unsigned long)c.pixelFormat,(int)c.blendingEnabled,
            (unsigned long)c.sourceRGBBlendFactor,(unsigned long)c.destinationRGBBlendFactor,(unsigned long)c.rgbBlendOperation,
            (unsigned long)c.sourceAlphaBlendFactor,(unsigned long)c.destinationAlphaBlendFactor,(unsigned long)c.alphaBlendOperation,
            (unsigned long)c.writeMask];
    }
    if (mesh) return line;
    if (p.vertexDescriptor) for (unsigned i=0;i<31;i++) {
        MTLVertexAttributeDescriptor *a=p.vertexDescriptor.attributes[i];
        if (a.format!=MTLVertexFormatInvalid)
            [line appendFormat:@" a%u:%lu:%lu:%lu",i,(unsigned long)a.format,(unsigned long)a.offset,(unsigned long)a.bufferIndex];
    }
    if (p.vertexDescriptor) for (unsigned i=0;i<31;i++) {
        MTLVertexBufferLayoutDescriptor *l=p.vertexDescriptor.layouts[i];
        if (l.stride) [line appendFormat:@" l%u:%lu:%lu:%lu",i,(unsigned long)l.stride,(unsigned long)l.stepFunction,(unsigned long)l.stepRate];
    }
    return line;
}
static void note_pipeline(NSString *line)
{
    if (!g_known_pipelines) return;
    @synchronized (g_known_pipelines) {
        if ([g_known_pipelines containsObject:line]) return;
        [g_known_pipelines addObject:line];
        FILE *f=fopen(pipeline_file().fileSystemRepresentation,"a");
        if (f) { fprintf(f,"%s\n",line.UTF8String); fclose(f); }
    }
}
/* Libraries of one warm-up, shared by its threads: many pipelines use the same shader. */
static id<MTLFunction> warm_function(NSMutableDictionary<NSString *, id<MTLLibrary>> *libraries, NSString *key, NSString *entry)
{
    id<MTLLibrary> library;
    if ([key isEqualToString:@"builtin"]) library=builtin_library();
    else {
        @synchronized (libraries) { library=libraries[key]; }
        if (!library) {
            NSData *keep=packed(key,YES); if (!keep) return nil;
            library=entry_library(keep,key,NULL); if (!library) return nil;
            @synchronized (libraries) { libraries[key]=library; }
        }
    }
    return [library newFunctionWithName:entry];
}
static void copy_mesh_state(MTLMeshRenderPipelineDescriptor *mp, MTLRenderPipelineDescriptor *p)
{
    mp.fragmentFunction=p.fragmentFunction;
    mp.alphaToCoverageEnabled=p.alphaToCoverageEnabled; mp.rasterSampleCount=p.rasterSampleCount;
    mp.depthAttachmentPixelFormat=p.depthAttachmentPixelFormat; mp.stencilAttachmentPixelFormat=p.stencilAttachmentPixelFormat;
}
/* *mesh is set for a mesh pipeline and is then the one to create. */
static MTLRenderPipelineDescriptor *read_pipeline(NSString *line, NSMutableDictionary<NSString *, id<MTLLibrary>> *libraries, MTLMeshRenderPipelineDescriptor **mesh)
{
    *mesh=nil;
    NSArray<NSString *> *w=[line componentsSeparatedByString:@" "];
    BOOL meshed=[w[0] isEqualToString:@"m"];
    if (w.count<9 || (!meshed && ![w[0] isEqualToString:@"r"]) || (meshed && ![g_device supportsFamily:MTLGPUFamilyApple7])) return nil;
    MTLRenderPipelineDescriptor *p=[MTLRenderPipelineDescriptor new];
    id<MTLFunction> first=warm_function(libraries,w[1],w[2]); if (!first) return nil;
    if (meshed) { *mesh=[MTLMeshRenderPipelineDescriptor new]; (*mesh).meshFunction=first; } else p.vertexFunction=first;
    if (![w[3] isEqualToString:@"-"]) { p.fragmentFunction=warm_function(libraries,w[3],w[4]); if (!p.fragmentFunction) return nil; }
    p.rasterSampleCount=(NSUInteger)w[5].integerValue; p.alphaToCoverageEnabled=w[6].integerValue!=0;
    p.depthAttachmentPixelFormat=(MTLPixelFormat)w[7].integerValue; p.stencilAttachmentPixelFormat=(MTLPixelFormat)w[8].integerValue;
    MTLVertexDescriptor *vd=nil;
    for (NSUInteger k=9;k<w.count;k++) {
        unsigned i; unsigned long v[9]; const char *t=w[k].UTF8String;
        if (sscanf(t,"c%u:%lu:%lu:%lu:%lu:%lu:%lu:%lu:%lu:%lu",&i,v,v+1,v+2,v+3,v+4,v+5,v+6,v+7,v+8)==10 && i<8) {
            MTLRenderPipelineColorAttachmentDescriptor *c=(meshed?(*mesh).colorAttachments:p.colorAttachments)[i];
            c.pixelFormat=(MTLPixelFormat)v[0]; c.blendingEnabled=v[1]!=0;
            c.sourceRGBBlendFactor=(MTLBlendFactor)v[2]; c.destinationRGBBlendFactor=(MTLBlendFactor)v[3]; c.rgbBlendOperation=(MTLBlendOperation)v[4];
            c.sourceAlphaBlendFactor=(MTLBlendFactor)v[5]; c.destinationAlphaBlendFactor=(MTLBlendFactor)v[6]; c.alphaBlendOperation=(MTLBlendOperation)v[7];
            c.writeMask=(MTLColorWriteMask)v[8];
        } else if (sscanf(t,"a%u:%lu:%lu:%lu",&i,v,v+1,v+2)==4 && i<31 && v[2]<31) {
            if (!vd) vd=[MTLVertexDescriptor vertexDescriptor];
            vd.attributes[i].format=(MTLVertexFormat)v[0]; vd.attributes[i].offset=v[1]; vd.attributes[i].bufferIndex=v[2];
        } else if (sscanf(t,"l%u:%lu:%lu:%lu",&i,v,v+1,v+2)==4 && i<31) {
            if (!vd) vd=[MTLVertexDescriptor vertexDescriptor];
            vd.layouts[i].stride=v[0]; vd.layouts[i].stepFunction=(MTLVertexStepFunction)v[1]; vd.layouts[i].stepRate=v[2];
        } else return nil;
    }
    p.vertexDescriptor=vd;
    if (meshed) copy_mesh_state(*mesh,p);
    return p;
}
static void warm_pipelines(void)
{
    NSMutableOrderedSet<NSString *> *lines=[NSMutableOrderedSet orderedSet];
    NSURL *shipped=[[NSBundle mainBundle] URLForResource:@"x2_pipelines" withExtension:@"txt" subdirectory:@"shaders"];
    for (NSString *path in @[shipped?shipped.path:@"",pipeline_file()]) {
        NSString *text=[NSString stringWithContentsOfFile:path encoding:NSUTF8StringEncoding error:NULL];
        for (NSString *line in [text componentsSeparatedByCharactersInSet:NSCharacterSet.newlineCharacterSet])
            if (line.length) [lines addObject:line];
    }
    g_known_pipelines=[NSMutableSet setWithArray:lines.array];
    const char *off=getenv("X2_PSO_WARM");
    if (!lines.count || (off && off[0]=='0')) return;
    enum { WORKERS=3 };
    NSArray<NSString *> *work=lines.array;
    NSMutableDictionary<NSString *, id<MTLLibrary>> *libraries=[NSMutableDictionary dictionary];
    static _Atomic unsigned next, made, slow, meshes, mesh_slow, running=WORKERS;     /* runs once */
    static _Atomic uint64_t mesh_ns;
    uint64_t start=now_ns();
    builtin_library();                                             /* made here, before other threads ask */
    for (int k=0;k<WORKERS;k++) dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY,0),^{
        for (unsigned i;(i=atomic_fetch_add(&next,1))<work.count;) @autoreleasepool {
            MTLMeshRenderPipelineDescriptor *mesh; MTLRenderPipelineDescriptor *p=read_pipeline(work[i],libraries,&mesh); if (!p) continue;
            uint64_t t0=now_ns();
            id<MTLRenderPipelineState> state=mesh?[g_device newRenderPipelineStateWithMeshDescriptor:mesh options:MTLPipelineOptionNone reflection:nil error:NULL]:
                [g_device newRenderPipelineStateWithDescriptor:p error:NULL];
            if (state) atomic_fetch_add(&made,1);
            uint64_t took=now_ns()-t0; if (took>5000000) atomic_fetch_add(&slow,1);
            if (mesh) {
                atomic_fetch_add(&meshes,1); if (took>5000000) atomic_fetch_add(&mesh_slow,1);
                atomic_fetch_add(&mesh_ns,took);
            }
        }
        if (atomic_fetch_sub(&running,1)==1) {
            if (atomic_load(&g_msl_count)) fprintf(stderr,"x2 Metal: %u shaders compiled from source, %.1f s of compile time\n",
                                                   atomic_load(&g_msl_count),atomic_load(&g_msl_ns)/1e9);
            fprintf(stderr,"x2 Metal: pipelines prepared %u of %lu in %.1f s, %u compiled now; mesh pipelines %u, %u compiled now, %.0f ms\n",
                    atomic_load(&made),(unsigned long)work.count,(now_ns()-start)/1e9,atomic_load(&slow),
                    atomic_load(&meshes),atomic_load(&mesh_slow),atomic_load(&mesh_ns)/1e6);
        }
    });
}
/* The mesh function for these shaders, or nil when the pack has none. */
static X2MetalMesh *mesh_function(X2MetalShader *vs, X2MetalShader *hs, X2MetalShader *last)
{
    static NSMutableDictionary<NSData *, id> *known; static int supported=-1;
    if (supported<0) {
        const char *e=getenv("X2_MESH");
        supported=(!e || e[0]!='0') && [g_device supportsFamily:MTLGPUFamilyApple7]; known=[NSMutableDictionary dictionary];
    }
    if (!supported) return nil;
    uint64_t serials[3]={vs.serial,hs.serial,last.serial};
    static uint64_t memo_key[64][3]; static __strong X2MetalMesh *memo[64];
    unsigned at=(unsigned)((serials[0]*31u+serials[1]*7u+serials[2])&63u);
    if (memo[at] && !memcmp(memo_key[at],serials,sizeof serials)) return memo[at];
    NSData *key=[NSData dataWithBytes:serials length:sizeof serials]; id found=known[key];
    if (!found) {
        found=NSNull.null;
        NSData *text=[[NSString stringWithFormat:@"%@%@%@",vs.key,hs?hs.key:@"",last.key] dataUsingEncoding:NSASCIIStringEncoding];
        NSString *name=shader_key(text.bytes,text.length); NSError *error=nil;
        NSData *library=packed(name,YES); NSDictionary *interface=library?shader_interface(name):nil;
        X2MetalMesh *m=[X2MetalMesh new];
        if (interface) {
            m.library=entry_library(library,name,&error); m.function=[m.library newFunctionWithName:@"x2_mesh_main"];
        }
        if (m.function) {
            NSArray<NSArray *> *bases=@[interface[@"vs_base"],interface[@"hs_base"],interface[@"last_base"]];
            for (unsigned i=0;i<3;i++) for (unsigned k=0;k<3;k++) m->base[i][k]=[bases[i][k] unsignedIntValue];
            m->inputSlot=[interface[@"input_slot"] unsignedIntValue]; m->controlPoints=[interface[@"control_points"] unsignedIntValue];
            m->threads=[interface[@"threads"] unsignedIntValue];
            for (NSNumber *a in interface[@"attributes"]) if (m->attributeCount<16) m->attributes[m->attributeCount++]=a.unsignedCharValue;
            m.interface=interface; m.key=name; m->serial=++g_object_serial; found=m;
        } else fprintf(stderr,"x2 Metal: no mesh function for vs %.16s hs %.16s ds/gs %.16s: %s\n",vs.key.UTF8String,
                       hs?hs.key.UTF8String:"-",last.key.UTF8String,error?error.localizedDescription.UTF8String:"not in the pack");
        known[key]=found;
    }
    if (found==NSNull.null) return nil;
    memcpy(memo_key[at],serials,sizeof serials); return memo[at]=found;
}
static X2MetalPipeline *build_pipeline(const x2_gpu_draw *d, X2MetalMesh *mesh, X2MetalShader *vs, X2MetalShader *ps, id<MTLFunction> fragment,
                                       X2MetalLayout *layout, const x2_gpu_blend_target *normalized, __unsafe_unretained id<MTLTexture> const *colors,
                                       uint32_t ncolor, X2MetalResource *depth, X2MetalResource *attachment)
{
#define RETURN_FAILED(message) do { failed(message); return nil; } while (0)
    for (NSDictionary *input in ps.interface[@"inputs"]) {
        BOOL matched=NO;
        for (NSDictionary *output in mesh?mesh.interface[@"outputs"]:vs.interface[@"outputs"]) {
            if ([input[@"location"] unsignedIntValue]==[output[@"location"] unsignedIntValue] &&
                [input[@"index"] unsignedIntValue]==[output[@"index"] unsignedIntValue] &&
                [input[@"semantic"] caseInsensitiveCompare:output[@"semantic"]]==NSOrderedSame &&
                ([input[@"mask"] unsignedIntValue]&~[output[@"mask"] unsignedIntValue])==0) { matched=YES; break; }
        }
        if (!matched) RETURN_FAILED("VS/PS signatures do not match at their D3D register locations");
    }
    MTLRenderPipelineDescriptor *pipeline = [MTLRenderPipelineDescriptor new];
    pipeline.vertexFunction = d->topology==1 ? points_function(vs) : vs.function; pipeline.fragmentFunction = fragment;
    X2MetalPipeline *entry=[X2MetalPipeline new]; int *slots=entry->slots; uint32_t *classes=entry->classes;
    for (unsigned i=0;i<32;i++) { slots[i]=-1; classes[i]=0; }
    uint32_t next=[vs.interface[@"buffer_count"] unsignedIntValue];
    NSMutableArray *active_attributes=[NSMutableArray array];
    if ([vs.interface[@"vertex_inputs"] count] && !layout) RETURN_FAILED("vertex shader requires an input layout");
    for (NSDictionary *input in vs.interface[@"vertex_inputs"]) {
        BOOL matched=NO;
        for (NSDictionary *e in layout.elements) {
            if ([input[@"attribute"] unsignedIntValue]==[e[@"attribute"] unsignedIntValue] &&
                [input[@"index"] unsignedIntValue]==[e[@"index"] unsignedIntValue] &&
                [input[@"semantic"] caseInsensitiveCompare:e[@"semantic"]]==NSOrderedSame) { matched=YES; [active_attributes addObject:e]; break; }
        }
    }
    /* Inputs the layout does not supply read zero.  Metal rejects the pipeline
     * unless they are described, so they come from the zero buffer. */
    NSMutableArray<MTLVertexAttribute *> *missing=[NSMutableArray array];
    for (MTLVertexAttribute *a in pipeline.vertexFunction.vertexAttributes) {
        BOOL supplied=!a.active;
        for (NSDictionary *e in active_attributes) supplied|=[e[@"attribute"] unsignedIntValue]==a.attributeIndex;
        if (!supplied) [missing addObject:a];
    }
    MTLRenderPipelineColorAttachmentDescriptorArray *targets=pipeline.colorAttachments;
    MTLMeshRenderPipelineDescriptor *mp=nil;
    if (mesh) {
        mp=[MTLMeshRenderPipelineDescriptor new];
        mp.meshFunction=mesh.function; mp.fragmentFunction=fragment; targets=mp.colorAttachments;
        for (uint32_t i=0;i<mesh->attributeCount;i++) for (NSDictionary *e in active_attributes)
            if ([e[@"attribute"] unsignedIntValue]==mesh->attributes[i]) {
                entry->inputs[i].format=[e[@"format"] unsignedIntValue]; entry->inputs[i].slot=[e[@"slot"] unsignedIntValue];
                entry->inputs[i].offset=[e[@"offset"] unsignedIntValue]; entry->inputs[i].instance=[e[@"class"] unsignedIntValue];
                entry->inputs[i].rate=[e[@"rate"] unsignedIntValue];
                if (entry->inputs[i].slot>=32) RETURN_FAILED("vertex layout slot out of range");
            }
    } else if (active_attributes.count || missing.count) {
        MTLVertexDescriptor *vd=[MTLVertexDescriptor vertexDescriptor];
        for (NSDictionary *e in active_attributes) {
            uint32_t attribute=[e[@"attribute"] unsignedIntValue],slot=[e[@"slot"] unsignedIntValue];
            if (slot>=32 || attribute>=31) RETURN_FAILED("vertex layout slot out of range");
            if (slots[slot]<0) {
                if (next>=31 || !vertex_buffer(d,slot)->resource) RETURN_FAILED("vertex buffer unavailable or binding limit reached");
                slots[slot]=(int)next++; entry->slotMask|=1u<<slot;
                vd.layouts[slots[slot]].stride=vertex_buffer(d,slot)->stride;
                classes[slot]=[e[@"class"] unsignedIntValue]; uint32_t rate=[e[@"rate"] unsignedIntValue];
                BOOL constant=!vertex_buffer(d,slot)->stride || (classes[slot] && !rate);
                vd.layouts[slots[slot]].stepFunction=constant?MTLVertexStepFunctionConstant:classes[slot]?MTLVertexStepFunctionPerInstance:MTLVertexStepFunctionPerVertex;
                vd.layouts[slots[slot]].stepRate=constant?0:classes[slot]?rate:1;
            }
            vd.attributes[attribute].format=vertex_format([e[@"format"] unsignedIntValue]);
            vd.attributes[attribute].offset=[e[@"offset"] unsignedIntValue]; vd.attributes[attribute].bufferIndex=slots[slot];
            if (!vertex_buffer(d,slot)->stride) {
                NSUInteger end=vd.attributes[attribute].offset+vertex_bytes([e[@"format"] unsignedIntValue]);
                vd.layouts[slots[slot]].stride=MAX(vd.layouts[slots[slot]].stride,(end+3)&~(NSUInteger)3);
            }
        }
        if (missing.count) {
            if (next>=31) RETURN_FAILED("vertex buffer binding limit reached");
            entry->zeroIndex=next++;
            vd.layouts[entry->zeroIndex].stride=16;
            vd.layouts[entry->zeroIndex].stepFunction=MTLVertexStepFunctionConstant; vd.layouts[entry->zeroIndex].stepRate=0;
            for (MTLVertexAttribute *a in missing) {
                MTLDataType t=a.attributeType;
                vd.attributes[a.attributeIndex].format=t>=MTLDataTypeInt && t<=MTLDataTypeInt4?MTLVertexFormatInt4:
                    t>=MTLDataTypeUInt && t<=MTLDataTypeUInt4?MTLVertexFormatUInt4:MTLVertexFormatFloat4;
                vd.attributes[a.attributeIndex].offset=0; vd.attributes[a.attributeIndex].bufferIndex=entry->zeroIndex;
            }
        }
        pipeline.vertexDescriptor=vd;
    }
    for (uint32_t i=0;i<ncolor;i++) {
        if (!colors[i]) continue;
        targets[i].pixelFormat=colors[i].pixelFormat;
        x2_gpu_blend_target blend=normalized[i];
        MTLBlendFactor source,destination,sourceAlpha,destinationAlpha;
        if (!blend_factor(blend.source,NO,&source) || !blend_factor(blend.destination,NO,&destination) ||
            !blend_factor(blend.source_alpha,YES,&sourceAlpha) || !blend_factor(blend.destination_alpha,YES,&destinationAlpha)) return nil;
        MTLRenderPipelineColorAttachmentDescriptor *ca=targets[i];
        ca.blendingEnabled=blend.enable; ca.sourceRGBBlendFactor=source; ca.destinationRGBBlendFactor=destination;
        ca.sourceAlphaBlendFactor=sourceAlpha; ca.destinationAlphaBlendFactor=destinationAlpha;
        ca.rgbBlendOperation=(MTLBlendOperation)(blend.operation-1); ca.alphaBlendOperation=(MTLBlendOperation)(blend.operation_alpha-1);
        ca.writeMask=((blend.write_mask&1)?MTLColorWriteMaskRed:0)|((blend.write_mask&2)?MTLColorWriteMaskGreen:0)|
                     ((blend.write_mask&4)?MTLColorWriteMaskBlue:0)|((blend.write_mask&8)?MTLColorWriteMaskAlpha:0);
    }
    if (d->blend.alpha_to_coverage && ps && !ps.interface[@"writes_coverage"])
        RETURN_FAILED("alpha-to-coverage requires current shader coverage metadata; rebuild shaders");
    pipeline.alphaToCoverageEnabled=d->blend.alpha_to_coverage && ![ps.interface[@"writes_coverage"] boolValue];
    pipeline.depthAttachmentPixelFormat=depth?depth.texture.pixelFormat:MTLPixelFormatInvalid;
    pipeline.stencilAttachmentPixelFormat=has_stencil(depth.texture)?depth.texture.pixelFormat:MTLPixelFormatInvalid;
    pipeline.rasterSampleCount = attachment.texture.sampleCount;
    NSError *error=nil;
    pso_init();
    if (g_pso_archive) pipeline.binaryArchives=@[g_pso_archive];
    uint64_t t0=now_ns();
    if (mp) {
        copy_mesh_state(mp,pipeline);
        entry.state=[g_device newRenderPipelineStateWithMeshDescriptor:mp options:MTLPipelineOptionNone reflection:nil error:&error];
    } else entry.state=[g_device newRenderPipelineStateWithDescriptor:pipeline error:&error];
    uint64_t took=now_ns()-t0;
    g_pso_ns+=took; g_pso_count++;
    extern double x2_win64_since_entry(void);
    if (took>5000000) {    /* not in the system's cache: compiled now, on the draw thread */
        fprintf(stderr,"x2 Metal: slow pipeline %.1f ms at t=%.1f: vs %s ps %s\n",took/1e6,x2_win64_since_entry(),
                vs.key.UTF8String,ps?ps.key.UTF8String:"none");
    }
    if (!entry.state) { failed(error.localizedDescription.UTF8String ?: "Metal pipeline creation failed"); return nil; }
    note_pipeline(pipeline_line(pipeline,mp,mesh?mesh.key:vs.key,
        fragment && fragment==vs.depth24Function?vs.key:
        [fragment.name isEqualToString:@"x2_depth_only"] || [fragment.name isEqualToString:@"x2_occlusion_count"]?@"builtin":ps.key));
    if (mesh) {
        fprintf(stderr,"x2 Metal: mesh pipeline vs %.16s %s ps %.16s, %.1f ms at t=%.1f\n",vs.key.UTF8String,
                mesh->threads>1?"tessellated":"geometry",ps?ps.key.UTF8String:"-",took/1e6,x2_win64_since_entry());
        return entry;
    }
    if (g_pso_harvest && [g_pso_harvest addRenderPipelineFunctionsWithDescriptor:pipeline error:&error]) g_pso_harvested++;
    return entry;
#undef RETURN_FAILED
}
/* Everything a render pipeline and its vertex descriptor depend on. */
typedef struct { uint64_t vs, ps, layout, mesh; uint32_t color, depth, samples; uint8_t d24, a2c, variant, points; uint16_t strides[32]; } x2_pipeline_key;
/* The color side of a draw's state: normalized blend state and formats of its
 * targets.  Built once per distinct input and found again by comparing with the
 * last one, since a pass draws mostly with one blend state; id is equal exactly
 * when formats and normalized state are, so pipeline keys carry it instead. */
typedef struct x2_color_state {
    struct x2_color_state *next;
    x2_gpu_blend_desc input; uint32_t count, formats[8];
    x2_gpu_blend_target blends[8];
    uint32_t id, written;            /* written: targets with a color write mask */
    BOOL dual;
} x2_color_state;
static const x2_color_state *color_state(const x2_gpu_draw *d, const uint32_t formats[8], uint32_t count)
{
    static x2_color_state *last, *buckets[256]; static uint32_t ids;
    /* Without independent blending only target 0 holds data. */
    size_t used=offsetof(x2_gpu_blend_desc,targets)+(d->blend.independent?8:1)*sizeof d->blend.targets[0];
    if (last && last->count==count && !memcmp(last->formats,formats,sizeof last->formats) &&
        !memcmp(&last->input,&d->blend,used)) return last;
    uint64_t h=count; const uint32_t *w=(const uint32_t *)&d->blend;
    for (unsigned i=0;i<used/4;i++) h=(h^w[i])*0x100000001B3ull;
    for (unsigned i=0;i<8;i++) h=(h^formats[i])*0x100000001B3ull;
    x2_color_state **bucket=&buckets[(h^h>>32)&255];
    for (x2_color_state *c=*bucket;c;c=c->next)
        if (c->count==count && !memcmp(c->formats,formats,sizeof c->formats) && !memcmp(&c->input,&d->blend,used)) return last=c;
    x2_color_state fresh; memset(&fresh,0,sizeof fresh);
    memcpy(&fresh.input,&d->blend,used); fresh.count=count; memcpy(fresh.formats,formats,sizeof fresh.formats);
    for (uint32_t i=0;i<count;i++) {
        /* Without IndependentBlendEnable every target uses target 0's state. */
        x2_gpu_blend_target blend=d->blend.targets[d->blend.independent?i:0];
        if (blend.write_mask) fresh.written|=1u<<i;
        if (!formats[i]) continue;
        if (!blend.enable) { blend.source=blend.source_alpha=2; blend.destination=blend.destination_alpha=1; blend.operation=blend.operation_alpha=1; }
        if (blend.operation<1 || blend.operation>5 || blend.operation_alpha<1 || blend.operation_alpha>5 || (blend.write_mask&~15)) {
            failed("invalid blend operation or write mask"); return NULL;
        }
        /* MIN/MAX do not use factors. Normalize ignored values in the cache. */
        if (blend.operation>=4) { blend.source=2; blend.destination=1; }
        if (blend.operation_alpha>=4) { blend.source_alpha=2; blend.destination_alpha=1; }
        memset(blend.reserved,0,sizeof blend.reserved);
        /* SRC1 factors read the shader's second output as color(0) index(1). */
        uint32_t factors[4]={blend.source,blend.destination,blend.source_alpha,blend.destination_alpha};
        for (unsigned f=0;f<4;f++) if (factors[f]>=16 && factors[f]<=19) fresh.dual=YES;
        fresh.blends[i]=blend;
    }
    if (fresh.dual && (count!=1 || !formats[0])) { failed("dual-source blending requires render target 0 alone"); return NULL; }
    for (unsigned b=0;b<256 && !fresh.id;b++) for (x2_color_state *c=buckets[b];c;c=c->next)
        if (!memcmp(c->formats,formats,sizeof c->formats) && !memcmp(c->blends,fresh.blends,sizeof c->blends)) { fresh.id=c->id; break; }
    if (!fresh.id) fresh.id=++ids;
    x2_color_state *kept=malloc(sizeof *kept); if (!kept) { failed("out of memory"); return NULL; }
    *kept=fresh; kept->next=*bucket; *bucket=kept;
    return last=kept;
}
/* The targets of the last draw, resolved and checked against each other; most
 * draws repeat them.  Freeing any resource forgets them (destroy_storage). */
static struct {
    BOOL valid; uint32_t count, depth_sub, r_sub; const void *depth;
    void *targets[8]; uint32_t subs[8], formats[8], pixels[8];
    __unsafe_unretained id<MTLTexture> colors[8]; __unsafe_unretained X2MetalResource *r;
    MTLSize size;
} g_targets;
static void forget_targets(void) { g_targets.valid=NO; }
static int resolve_targets(const x2_gpu_draw *d)
{
    __unsafe_unretained X2MetalResource *depth=(__bridge X2MetalResource *)d->depth, *r=nil; uint32_t r_sub=0;
    g_targets.valid=NO;
    memset(g_targets.pixels,0,sizeof g_targets.pixels);
    for (uint32_t i=0;i<8;i++) g_targets.colors[i]=nil;
    for (uint32_t i=0;i<d->target_count;i++) {
        __unsafe_unretained X2MetalResource *t=(__bridge X2MetalResource *)d->targets[i];
        if (!t) continue;
        if (!t->targetView || t->targetFormat!=d->target_formats[i]) {
            id<MTLTexture> view=color_texture_for_view(t,d->target_formats[i]);
            if (!view) return 0;
            t->targetView=view; t->targetFormat=d->target_formats[i];
        }
        g_targets.colors[i]=t->targetView; g_targets.pixels[i]=(uint32_t)t->targetView.pixelFormat;
        if (!r) { r=t; r_sub=d->target_subs[i]; }
        else if (t->_desc.samples!=r->_desc.samples ||
                 size_of(t,d->target_subs[i]%t->_desc.mips).width!=size_of(r,r_sub%r->_desc.mips).width ||
                 size_of(t,d->target_subs[i]%t->_desc.mips).height!=size_of(r,r_sub%r->_desc.mips).height)
            return failed("render target sizes or sample counts differ");
    }
    if (r && depth && (r->_desc.samples!=depth->_desc.samples ||
        size_of(r,r_sub%r->_desc.mips).width!=size_of(depth,d->depth_sub%depth->_desc.mips).width ||
        size_of(r,r_sub%r->_desc.mips).height!=size_of(depth,d->depth_sub%depth->_desc.mips).height))
        return failed("color and depth attachment sizes or sample counts differ");
    if (r || depth) g_targets.size=size_of(r?:depth,(r?r_sub:d->depth_sub)%(r?:depth)->_desc.mips);
    g_targets.r=r; g_targets.r_sub=r_sub; g_targets.depth=d->depth; g_targets.depth_sub=d->depth_sub; g_targets.count=d->target_count;
    memcpy(g_targets.targets,d->targets,sizeof g_targets.targets);
    memcpy(g_targets.subs,d->target_subs,sizeof g_targets.subs);
    memcpy(g_targets.formats,d->target_formats,sizeof g_targets.formats);
    g_targets.valid=YES;
    return 1;
}
/* Draw arguments {vertices, instances, ...} as the mesh grid {vertices,
 * instances, 1}: the GPU copies the two counts in front of a constant 1. */
static id<MTLBuffer> g_mesh_args; static uint32_t g_mesh_args_next;
enum { MESH_ARGS=4096 };
static int mesh_arguments(const x2_gpu_draw *d, NSUInteger *offset)
{
    __unsafe_unretained X2MetalResource *args=(__bridge X2MetalResource *)d->indirect;
    if (!args->_buffer || d->indirect_offset%4 || (uint64_t)d->indirect_offset+16>args->bufferLength)
        return failed("indirect draw arguments are out of the buffer");
    if (!g_mesh_args) {
        g_mesh_args=[g_device newBufferWithLength:MESH_ARGS*16 options:MTLResourceStorageModeShared];
        if (!g_mesh_args) return failed("mesh argument buffer allocation failed");
        uint32_t *p=g_mesh_args.contents; for (unsigned i=0;i<MESH_ARGS;i++) p[4*i+2]=1;
    }
    *offset=16*(NSUInteger)(g_mesh_args_next++%MESH_ARGS);
    id<MTLBlitCommandEncoder> blit=blit_encoder(); if (!blit) return 0;
    [blit copyFromBuffer:args->_buffer sourceOffset:d->indirect_offset toBuffer:g_mesh_args destinationOffset:*offset size:8];
    [blit endEncoding];
    args.useSerial=g_serial;
    return 1;
}
/* Input assembler state of a mesh function (x2_input in tools/msl_mesh.py). */
typedef struct { uint32_t start, index_size; int32_t base_vertex; uint32_t reserved, attribute[16][4]; } x2_mesh_input;
static int draw_mesh(__unsafe_unretained id<MTLRenderCommandEncoder> encoder, const x2_gpu_draw *d, X2MetalMesh *mesh,
                     X2MetalPipeline *entry, NSUInteger args)
{
    x2_mesh_input in; memset(&in,0,sizeof in);
    in.start=d->start; in.base_vertex=d->base_vertex;
    NSUInteger slot=mesh->inputSlot;
    if (d->indexed) {
        __unsafe_unretained X2MetalResource *indices=(__bridge X2MetalResource *)d->index_buffer;
        uint32_t unit=d->index_format==57?2:d->index_format==42?4:0;
        if (!unit || !indices || !indices->_buffer || d->index_offset%unit ||
            d->index_offset+((uint64_t)d->start+d->count)*unit>indices->bufferLength) return failed("index buffer range or format is invalid");
        in.index_size=unit; indices.useSerial=g_serial;
        stage_buffer(encoder,X2_STAGE_MESH_VS,indices->_buffer,d->index_offset,slot+1);
    } else stage_buffer(encoder,X2_STAGE_MESH_VS,g_zero_constants,0,slot+1);
    for (uint32_t i=0;i<mesh->attributeCount;i++) {
        const x2_gpu_vertex_buffer *vb=entry->inputs[i].format?vertex_buffer(d,entry->inputs[i].slot):NULL;
        __unsafe_unretained X2MetalResource *r=vb?(__bridge X2MetalResource *)vb->resource:nil;
        if (!r) { stage_buffer(encoder,X2_STAGE_MESH_VS,g_zero_constants,0,slot+2+i); continue; }
        uint64_t offset=(uint64_t)vb->offset+entry->inputs[i].offset+(entry->inputs[i].instance?(uint64_t)d->first_instance*vb->stride:0);
        if (!r->_buffer || offset>=r->bufferLength) return failed("vertex buffer offset out of range");
        r.useSerial=g_serial;
        in.attribute[i][0]=entry->inputs[i].format; in.attribute[i][1]=vb->stride;
        in.attribute[i][2]=entry->inputs[i].instance; in.attribute[i][3]=entry->inputs[i].rate;
        stage_buffer(encoder,X2_STAGE_MESH_VS,r->_buffer,(NSUInteger)offset,slot+2+i);
    }
    [encoder setMeshBytes:&in length:sizeof in atIndex:slot];
    if (slot<RC_BUFFERS) g_rc.buffers[2][slot]=NULL;
    MTLSize none=MTLSizeMake(1,1,1), threads=MTLSizeMake(mesh->threads,1,1);
    if (d->indirect) [encoder drawMeshThreadgroupsWithIndirectBuffer:g_mesh_args indirectBufferOffset:args
                                       threadsPerObjectThreadgroup:none threadsPerMeshThreadgroup:threads];
    else if (d->count>=mesh->controlPoints) [encoder drawMeshThreadgroups:MTLSizeMake(d->count/mesh->controlPoints,d->instances,1)
                                       threadsPerObjectThreadgroup:none threadsPerMeshThreadgroup:threads];
    return 1;
}
static int draw(const x2_gpu_draw *d)
{
    uint64_t lock_start=g_phase_on?now_ns():0;
    BACKEND_LOCK;
    if (g_phase_on) { g_phase_mark=now_ns(); g_lock_wait_ns+=g_phase_mark-lock_start; }
    return g_fi_on>0 ? draw_with_ui(d) : draw_one(d);
}
static int draw_one(const x2_gpu_draw *d)
{
    @autoreleasepool {
        /* r and color name the first bound render target; size, sample
         * count and scissor bounds follow it, as all bound targets must match. */
        if (d->target_count>8) return failed("more than eight render targets");
        uint32_t ncolor=d->target_count;
        if (!(g_targets.valid && g_targets.count==ncolor && g_targets.depth==d->depth && g_targets.depth_sub==d->depth_sub &&
              !memcmp(g_targets.targets,d->targets,ncolor*sizeof *d->targets) &&
              !memcmp(g_targets.subs,d->target_subs,ncolor*sizeof *d->target_subs) &&
              !memcmp(g_targets.formats,d->target_formats,ncolor*sizeof *d->target_formats)) && !resolve_targets(d)) return 0;
        __unsafe_unretained id<MTLTexture> const *colors=g_targets.colors;
        /* Locals below are unretained, as in bind_stage: the D3D layer holds
         * every bound object for the draw, the targets hold their last view,
         * and pipeline, depth and function objects are held by their caches
         * or shaders.  Strong locals were a retain/release pair each per draw. */
        __unsafe_unretained X2MetalResource *r=g_targets.r; uint32_t r_sub=g_targets.r_sub;
        __unsafe_unretained X2MetalResource *depth = (__bridge X2MetalResource *)d->depth;
        __unsafe_unretained X2MetalShader *vs = (__bridge X2MetalShader *)d->vertex_shader;
        __unsafe_unretained X2MetalShader *ps = (__bridge X2MetalShader *)d->pixel_shader;
        if ((vs && !shader_ready(vs)) || (ps && !shader_ready(ps))) return failed("a shader of this draw did not compile");
        /* X2_D24_PLAIN=1 (measurement only): draw D24 targets as plain float
         * depth, without the depth-writing fragment variant, to see what the
         * D24 emulation costs on the GPU.  Depth bias units are then wrong. */
        static int d24_plain=-1;
        if (d24_plain<0) { const char *e=getenv("X2_D24_PLAIN"); d24_plain=e && e[0]=='1'; }
        BOOL d24=is_depth24(depth) && !d24_plain;
        __unsafe_unretained id<MTLFunction> fragment=d24?(ps?ps.depth24Function:vs.depth24Function):ps.function;
        if (d24 && ps && [ps.interface[@"early_fragment_tests"] boolValue])
            return failed("D24 with explicit early fragment tests requires an early-test implementation");
        if (d24 && !fragment && ps) {
            /* Bring-up fallback: the plain entry writes unquantized depth, so
             * equal-depth effects can shimmer, but the pass still renders. */
            static BOOL warned;
            if (!warned) { warned=YES; fprintf(stderr,"x2 Metal: D24 variant missing; using the plain pixel entry\n"); }
            fragment=ps.function;
        }
        if (!fragment) fragment=depth_only_function();
        if (!fragment) return failed("no fragment function available for a depth-only draw");
        __unsafe_unretained id<MTLTexture> depth_texture=nil; if (depth) depth_texture=depth->_texture;
        if (((!r || !r->_texture) && !depth_texture) || !vs.function) return failed("draw requires a color or depth attachment and a VS");
        X2_ENV_ONCE(gfx_trace, "X2_GFX_TRACE");
        if (gfx_trace) {
            static NSMutableSet *pairs;
            if (!pairs) pairs=[NSMutableSet set];
            NSString *pair=[NSString stringWithFormat:@"%@/%@",vs.key,ps?ps.key:@"-"];
            if (![pairs containsObject:pair]) {
                [pairs addObject:pair];
                fprintf(stderr,"x2 Metal: draw pair vs=%s ps=%s targets=%u\n",
                        vs.key.UTF8String,ps?ps.key.UTF8String:"-",ncolor);
            }
        }
        if (depth && !is_depth_format(depth->pixel)) return failed("depth attachment has a non-depth format");
        __unsafe_unretained X2MetalResource *attachment=r?:depth;
        if (!d->indirect && (!d->count || !d->instances)) return 1;
        uint32_t activeMask=attachment->_desc.samples>=32?UINT32_MAX:(1u<<attachment->_desc.samples)-1;
        if (!(d->sample_mask&activeMask)) return 1;
        if ((d->sample_mask&activeMask)!=activeMask) return failed("partial multisample masks require shader coverage support");
        const x2_gpu_raster_desc *raster=&d->raster;
        if ((raster->fill!=2 && raster->fill!=3) || raster->cull<1 || raster->cull>3) return failed("invalid rasterizer fill or cull mode");
        /* Metal's bias units depend on the physical depth representation.
         * In particular D24 is stored as float32. Do not map its integer bias
         * directly until the primitive-level conversion is implemented. */
        if ((d->topology==2 || d->topology==3) && (raster->multisample || raster->antialiased_line))
            return failed("antialiased or quadrilateral line rasterization is not implemented");
        MTLScissorRect scissor={0,0,0,0};
        if (raster->scissor) {
            MTLSize size=g_targets.size;
            int64_t left=MAX(0,d->scissor.left),top=MAX(0,d->scissor.top);
            int64_t right=MIN((int64_t)size.width,d->scissor.right),bottom=MIN((int64_t)size.height,d->scissor.bottom);
            if (left>=right || top>=bottom) return 1;
            scissor=(MTLScissorRect){(NSUInteger)left,(NSUInteger)top,(NSUInteger)(right-left),(NSUInteger)(bottom-top)};
        }
        /* Hull and domain or geometry shaders run in a mesh function.  Without
         * one a geometry shader is left out, as if none were bound. */
        __unsafe_unretained X2MetalMesh *mesh=nil;
        __unsafe_unretained X2MetalShader *hull=nil, *last=nil;
        if (d->expand) {
            hull=(__bridge X2MetalShader *)d->expand->hull_shader; last=(__bridge X2MetalShader *)d->expand->last_shader;
            if (hull ? d->topology>32 && d->topology<=64 : d->topology==1) mesh=mesh_function(vs,hull,last);
            if (mesh && hull && mesh->controlPoints!=d->topology-32) return failed("patch size differs from the hull shader's");
            if (mesh && d->indirect && mesh->controlPoints!=1) return failed("indirect patches of several control points");
        }
        MTLPrimitiveType primitive=MTLPrimitiveTypeTriangle;
        if (!mesh) switch (d->topology) {
        case 1: primitive = MTLPrimitiveTypePoint; break;
        case 2: primitive = MTLPrimitiveTypeLine; break;
        case 3: primitive = MTLPrimitiveTypeLineStrip; break;
        case 4: primitive = MTLPrimitiveTypeTriangle; break;
        case 5: primitive = MTLPrimitiveTypeTriangleStrip; break;
        default: return failed("unsupported primitive topology");
        }
        __unsafe_unretained X2MetalLayout *layout=(__bridge X2MetalLayout *)d->input_layout;
        const x2_color_state *cs=color_state(d,g_targets.pixels,ncolor); if (!cs) return 0;
        const x2_gpu_blend_target *blends=cs->blends; BOOL dual=cs->dual;
        if (dual) {
            fragment=ps?(d24?ps.dualSourceDepth24Function:ps.dualSourceFunction):nil;
            if (!fragment) return failed("dual-source blend needs the shader's offline dual-source entry; rebuild the shader cache");
        }
        /* A draw an occlusion query counts must run the depth test.  With no
         * pixel shader, every color write masked off and no depth or stencil
         * write, the draw has no visible effect and Apple GPUs skip it: the
         * visibility count stays zero although D3D11 counts the samples that
         * pass (measured: zero for any comparison but ALWAYS).  Give it a real
         * but neutral write instead -- target 0 blended as src*0 + dst*1. */
        /* A draw an occlusion query counts, without a pixel shader: count the
         * samples that pass depth/stencil ourselves (x2_occlusion_count), since
         * Metal's visibility count reads 0 for these once a real depth test is
         * on (see x2_depth_only.metal).  The result adds g_occ_counts[slot]. */
        BOOL occ_count=NO;
        X2_ENV_ONCE(occ_metal_only, "X2_OCC_METAL_COUNT");
        if (g_active_n && !ps && !d24 && !dual && !occ_metal_only) {
            static id<MTLFunction> counter;
            if (!counter) counter=[builtin_library() newFunctionWithName:@"x2_occlusion_count"];
            if (!counter) return failed("offline occlusion count fragment entry is missing");
            fragment=counter; occ_count=YES;
        } else if (g_active_n && ps) {
            static BOOL warned;
            if (!warned) { warned=YES; fprintf(stderr,"x2 Metal: occlusion query around a draw with a pixel shader: counted by Metal visibility results\n"); }
        }
        /* Binary key of everything the pipeline and its vertex descriptor
         * depend on, including the stride of every slot the layout names. */
        PHASE(0);
        x2_pipeline_key key_bytes;
        memset(&key_bytes,0,sizeof key_bytes);
        key_bytes.vs=vs.serial; key_bytes.ps=ps.serial; key_bytes.layout=layout.serial;
        key_bytes.color=cs->id; key_bytes.depth=depth?(uint32_t)depth->pixel:0;
        key_bytes.samples=attachment->_desc.samples; key_bytes.d24=d24; key_bytes.a2c=d->blend.alpha_to_coverage!=0; key_bytes.points=d->topology==1;
        key_bytes.mesh=mesh?mesh->serial:0;
        key_bytes.variant=occ_count;   /* same VS/PS/state, different fragment function */
        for (uint32_t rest=layout.slotMask;rest;rest&=rest-1) {
            unsigned i=(unsigned)__builtin_ctz(rest);
            if (vertex_buffer(d,i)->stride>UINT16_MAX) return failed("vertex buffer stride exceeds the D3D11 limit");
            key_bytes.strides[i]=(uint16_t)vertex_buffer(d,i)->stride;
        }
        /* Direct-mapped memo in front of the dictionary: no allocation or
         * lock for a pipeline seen recently (draws hold the backend lock). */
        static x2_pipeline_key memo_key[4096]; static __strong X2MetalPipeline *memo_entry[4096];
        uint64_t h=(key_bytes.vs*0x9E3779B97F4A7C15ull ^ key_bytes.ps*0xC2B2AE3D27D4EB4Full ^ key_bytes.layout*0x165667B19E3779F9ull
                    ^ (uint64_t)key_bytes.color<<40 ^ (uint64_t)key_bytes.depth<<8 ^ (uint64_t)key_bytes.points<<7 ^ occ_count ^ key_bytes.mesh*0x27D4EB2F165667C5ull);
        h^=h>>31; h*=0xD6E8FEB86659FD93ull;
        unsigned slot=(unsigned)(h>>52);
        __unsafe_unretained X2MetalPipeline *entry=nil;
        if (memo_entry[slot] && !memcmp(&memo_key[slot],&key_bytes,sizeof key_bytes)) entry=memo_entry[slot];
        if (!entry) {
            NSData *key=[NSData dataWithBytes:&key_bytes length:sizeof key_bytes];
            X2MetalPipeline *found=nil;      /* strong until the memo holds it */
            @synchronized (g_pipelines) { found=g_pipelines[key]; }
            if (!found) {
                found=build_pipeline(d,mesh,vs,ps,fragment,layout,blends,colors,ncolor,depth,attachment);
                if (!found) return 0;
                @synchronized (g_pipelines) { g_pipelines[key]=found; }
                g_pipeline_builds++;
            }
            memo_key[slot]=key_bytes; memo_entry[slot]=found; entry=found;
        }
        __unsafe_unretained id<MTLRenderPipelineState> state=entry->_state;
        const int *slots=entry->slots; const uint32_t *classes=entry->classes;
        PHASE(1);
        __unsafe_unretained id<MTLDepthStencilState> ds=nil;
        if (depth) {
            /* X2_OCC_DEPTH_ALWAYS=1 (diagnostic): draws inside an occlusion
             * query pass the depth test, separating "the box rasterizes no
             * samples" from "the depth test rejects them". */
            X2_ENV_ONCE(occ_always, "X2_OCC_DEPTH_ALWAYS");
            /* X2_OCC_CMP=<D3D11_COMPARISON value 1..8> (diagnostic): the depth
             * comparison of draws inside an occlusion query. */
            static int occ_cmp=-1;
            if (occ_cmp<0) { const char *e=getenv("X2_OCC_CMP"); occ_cmp=e?atoi(e):0; }
            if ((occ_always || (occ_cmp>=1 && occ_cmp<=8)) && g_active_n) {
                x2_gpu_draw copy=*d; copy.depth_state.comparison=occ_always?8:(uint32_t)occ_cmp;
                ds=depth_state(&copy,depth);
            } else ds=depth_state(d,depth);
            if (!ds) return 0;
        }
        /* Resolve shader views first: materializing a depth or decoded BC view
         * encodes transfers, which must not interrupt the render encoder.
         * bind_resolved sets what this finds once the pass is open. */
        g_draw_depth=depth; g_bound_n=0; g_raw_count[X2_STAGE_FRAGMENT]=0;
        NSUInteger mesh_args=0;
        if (mesh) {
            memcpy(g_mesh_base,mesh->base,sizeof g_mesh_base); g_raw_count[X2_STAGE_MESH_HS]=0;
            if (hull && !bind_stage(nil,hull,&d->expand->hs,X2_STAGE_MESH_HS,NULL)) return 0;
            if (!bind_stage(nil,last,&d->expand->last,X2_STAGE_MESH_LAST,NULL)) return 0;
            if (d->indirect && !mesh_arguments(d,&mesh_args)) return 0;
        }
        if (!bind_stage(nil,vs,&d->vs,mesh?X2_STAGE_MESH_VS:X2_STAGE_VERTEX,NULL) || (ps && !bind_stage(nil,ps,&d->ps,X2_STAGE_FRAGMENT,NULL))) return 0;
        PHASE(2);
        BOOL visibility=g_active_n!=0;
        if (visibility) {
            /* X2_OCC_TRACE=1 (diagnostic): the state of the first draws made
             * while an occlusion query is open, to compare against what the
             * query's sample count implies. */
            /* X2_OCC_TRACE=<n>: skip the first n such draws, then print 64. */
            static long occ_skip=-2, occ_traced;
            if (occ_skip==-2) { const char *e=getenv("X2_OCC_TRACE"); occ_skip=e?atol(e):-1; }
            if (occ_skip>0) occ_skip--;
            else if (occ_skip==0 && occ_traced < 64) {
                /* X2_OCC_DEPTH_DUMP=1: before the first traced draw, write the
                 * depth plane the query tests against to
                 * Documents/x2_occ_depth.bin (u32 width, height, row pitch,
                 * then rows of float32), to project the traced boxes onto. */
                X2_ENV_ONCE(occ_dump, "X2_OCC_DEPTH_DUMP");
                if (occ_dump && !occ_traced && depth && is_depth(depth.texture)) {
                    id<MTLBuffer> plane=download_plane(depth,d->depth_sub,4,MTLBlitOptionDepthFromDepthStencil);
                    NSUInteger mip,slice; subresource(depth,d->depth_sub,&mip,&slice); MTLSize sz=size_of(depth,mip);
                    char path[1100]; const char *home=getenv("HOME");
                    snprintf(path,sizeof path,"%s/Documents/x2_occ_depth.bin",home?home:".");
                    FILE *f=plane?fopen(path,"wb"):NULL;
                    if (f) {
                        uint32_t head[3]={(uint32_t)sz.width,(uint32_t)sz.height,(uint32_t)((sz.width*4+255)&~(NSUInteger)255)};
                        fwrite(head,sizeof head,1,f); fwrite(plane.contents,(size_t)head[2]*head[1],1,f); fclose(f);
                        fprintf(stderr,"x2 Metal: occlusion depth dumped to %s (%ux%u)\n",path,head[0],head[1]);
                    } else fprintf(stderr,"x2 Metal: occlusion depth dump failed: %s\n",g_error);
                }
                occ_traced++;
                if (g_occ_trace_nslots<64) g_occ_trace_slots[g_occ_trace_nslots++]=g_visibility_next%VISIBILITY_SLOTS;
                fprintf(stderr,"x2 Metal: query draw vs=%s ps=%s colors=%u depth=%lu d24=%d dtest=%u cmp=%u dwrite=%u flags=%u "
                        "stencil=%u cull=%u fill=%u vp=%.0fx%.0f@%.0f,%.0f z=%.3f..%.3f count=%u inst=%u topo=%u att=%lux%lu\n",
                        vs.key.UTF8String,ps?ps.key.UTF8String:"-",ncolor,depth?(unsigned long)depth.texture.pixelFormat:0ul,d24,
                        d->depth_state.enable,d->depth_state.comparison,d->depth_state.write_mask,d->depth_flags,
                        d->depth_state.stencil_enable,raster->cull,raster->fill,d->viewport.width,d->viewport.height,
                        d->viewport.x,d->viewport.y,d->viewport.near_z,d->viewport.far_z,d->count,d->instances,d->topology,
                        (unsigned long)attachment.texture.width,(unsigned long)attachment.texture.height);
                fprintf(stderr,"x2 Metal:   raster bias=%d slope=%g clamp=%g depth_clip=%u front_ccw=%u scissor=%u sample_mask=%#x stencil_ref=%u "
                        "blend0 en=%u mask=%u blend1 en=%u mask=%u indep=%u fmt0=%lu fmt1=%lu\n",
                        raster->depth_bias,raster->slope_bias,raster->bias_clamp,raster->depth_clip,raster->front_ccw,
                        raster->scissor,d->sample_mask,d->stencil_ref,
                        d->blend.targets[0].enable,d->blend.targets[0].write_mask,d->blend.targets[1].enable,d->blend.targets[1].write_mask,
                        d->blend.independent,colors[0]?(unsigned long)colors[0].pixelFormat:0ul,colors[1]?(unsigned long)colors[1].pixelFormat:0ul);
                for (NSDictionary *e in layout.elements) {
                    uint32_t sl=[e[@"slot"] unsignedIntValue], off=[e[@"offset"] unsignedIntValue];
                    X2MetalResource *b=sl<32?(__bridge X2MetalResource *)vertex_buffer(d,sl)->resource:nil;
                    uint64_t at=sl<32?vertex_buffer(d,sl)->offset+off:0;
                    const float *f=(b.buffer && at+16<=b.buffer.length)?(const float *)((const uint8_t *)b.buffer.contents+at):NULL;
                    fprintf(stderr,"x2 Metal:   input %s%u attr=%u slot=%u dxgi=%u off=%u class=%u | vb %p stride=%u boff=%u first=(%g %g %g %g)\n",
                            [e[@"semantic"] UTF8String],[e[@"index"] unsignedIntValue],[e[@"attribute"] unsignedIntValue],sl,
                            [e[@"format"] unsignedIntValue],off,[e[@"class"] unsignedIntValue],(__bridge void *)b.buffer,
                            sl<32?vertex_buffer(d,sl)->stride:0,sl<32?vertex_buffer(d,sl)->offset:0,
                            f?f[0]:0.f,f?f[1]:0.f,f?f[2]:0.f,f?f[3]:0.f);
                }
                if (d->indexed) {
                    X2MetalResource *ib=(__bridge X2MetalResource *)d->index_buffer;
                    uint64_t at=d->index_offset+(uint64_t)d->start*(d->index_format==57?2:4);
                    char idx[160]=""; int ia=0;
                    for (unsigned k=0;k<14 && ib.buffer && at+(k+1)*(d->index_format==57?2:4)<=ib.buffer.length;k++) {
                        const uint8_t *q=(const uint8_t *)ib.buffer.contents+at;
                        unsigned v=d->index_format==57?((const uint16_t *)q)[k]:((const uint32_t *)q)[k];
                        ia+=snprintf(idx+ia,sizeof idx-ia," %u",v);
                    }
                    fprintf(stderr,"x2 Metal:   index fmt=%u off=%u start=%u base_vertex=%d first_instance=%u indices:%s\n",
                            d->index_format,d->index_offset,d->start,d->base_vertex,d->first_instance,idx);
                }
                X2MetalResource *cb=(__bridge X2MetalResource *)d->vs.constant_buffers[0];
                X2MetalResource *vb=(__bridge X2MetalResource *)vertex_buffer(d,0)->resource;
                const float *m=cb && cb->chunk?(const float *)(cb->chunk->pub.bytes+cb->chunkOffset):
                               cb.buffer.length>=64?(const float *)cb.buffer.contents:NULL;
                const float *p=NULL;
                uint64_t at=vertex_buffer(d,0)->offset+(d->indexed?0:(uint64_t)d->start*vertex_buffer(d,0)->stride);
                if (vb.buffer && at+16<=vb.buffer.length) p=(const float *)((const uint8_t *)vb.buffer.contents+at);
                fprintf(stderr,"x2 Metal:   cb0 %p len=%lu m=[%g %g %g %g | %g %g %g %g | %g %g %g %g | %g %g %g %g] "
                        "vb %p off=%u stride=%u v0=(%g %g %g %g) start=%u indexed=%u\n",
                        (__bridge void *)cb.buffer,(unsigned long)cb.buffer.length,
                        m?m[0]:0.f,m?m[1]:0.f,m?m[2]:0.f,m?m[3]:0.f,m?m[4]:0.f,m?m[5]:0.f,m?m[6]:0.f,m?m[7]:0.f,
                        m?m[8]:0.f,m?m[9]:0.f,m?m[10]:0.f,m?m[11]:0.f,m?m[12]:0.f,m?m[13]:0.f,m?m[14]:0.f,m?m[15]:0.f,
                        (__bridge void *)vb.buffer,vertex_buffer(d,0)->offset,vertex_buffer(d,0)->stride,
                        p?p[0]:0.f,p?p[1]:0.f,p?p[2]:0.f,p?p[3]:0.f,d->start,d->indexed);
            }
        }
        NSUInteger place[18]; memset(place,0,sizeof place);
        for (uint32_t i=0;i<ncolor;i++) if (colors[i])
            subresource((__bridge X2MetalResource *)d->targets[i],d->target_subs[i],&place[2*i],&place[2*i+1]);
        if (depth) subresource(depth,d->depth_sub,&place[16],&place[17]);
        BOOL same=g_render && g_render_depth==depth_texture && !memcmp(place,g_render_place,sizeof place);
        for (uint32_t i=0;same && i<8;i++) same=g_render_colors[i]==(i<ncolor?colors[i]:nil);
        g_draws_since_commit++;
        if (same && g_pp_cur<g_pp_n) g_pp[g_pp_cur].draws++;
        if (!same) {
            if (g_render) g_break_sub=g_render_depth!=depth.texture ? 1 : memcmp(place,g_render_place,sizeof place) ? 2 : 3;
            end_render();
            if (commit_draws() && g_draws_since_commit>=commit_draws() && g_cmd && !flush(NO, X2_SYNC_SPLIT)) return 0;
            MTLRenderPassDescriptor *pass = [MTLRenderPassDescriptor renderPassDescriptor];
            for (uint32_t i=0;i<ncolor;i++) if (colors[i]) {
                MTLRenderPassColorAttachmentDescriptor *a=pass.colorAttachments[i];
                a.texture=colors[i]; a.level=place[2*i]; a.slice=place[2*i+1];
                a.loadAction=MTLLoadActionLoad; a.storeAction=MTLStoreActionStore;
            }
            if (depth) {
                NSUInteger mip,slice; subresource(depth,d->depth_sub,&mip,&slice);
                pass.depthAttachment.texture=depth.texture; pass.depthAttachment.level=mip; pass.depthAttachment.slice=slice;
                pass.depthAttachment.loadAction=MTLLoadActionLoad; pass.depthAttachment.storeAction=MTLStoreActionStore;
                if (has_stencil(depth.texture)) {
                    pass.stencilAttachment.texture=depth.texture; pass.stencilAttachment.level=mip; pass.stencilAttachment.slice=slice;
                    pass.stencilAttachment.loadAction=MTLLoadActionLoad; pass.stencilAttachment.storeAction=MTLStoreActionStore;
                }
            }
            pass.visibilityResultBuffer=g_visibility;
            take_clears(pass,ncolor);
            MTLSize whole=r?size_of(r,r_sub%r->_desc.mips):MTLSizeMake(0,0,0);
            if (r && !occ_count && !mesh && covers_target(d,vs,layout,whole.width,whole.height))
                for (uint32_t i=0;i<ncolor;i++)
                    if (colors[i] && pass.colorAttachments[i].loadAction==MTLLoadActionLoad && colors[i].sampleCount==1 &&
                        replaces_target(ps,i,&blends[i],colors[i].pixelFormat)) {
                        pass.colorAttachments[i].loadAction=MTLLoadActionDontCare;
                        g_loads_elided++;
                        g_load_elided_bytes+=(uint64_t)(colors[i].width>>place[2*i] ?: 1)*(colors[i].height>>place[2*i] ?: 1)*format_bytes(colors[i].pixelFormat);
                    }
            for (uint32_t i=0;i<ncolor;i++) if (colors[i]) {
                uint64_t b=(uint64_t)(colors[i].width>>place[2*i] ?: 1)*(colors[i].height>>place[2*i] ?: 1)*format_bytes(colors[i].pixelFormat);
                g_pass_color_bytes[i]=b; g_att_store+=b;
                if (pass.colorAttachments[i].loadAction==MTLLoadActionLoad) { g_att_load+=b; live_read(colors[i]); }
                else live_kill(colors[i],place[2*i],place[2*i+1]);
                live_store(colors[i],place[2*i],place[2*i+1],b);
            }
            if (depth) {
                id<MTLTexture> t=depth.texture;
                uint64_t b=(uint64_t)(t.width>>place[16] ?: 1)*(t.height>>place[16] ?: 1)*format_bytes(t.pixelFormat);
                g_pass_depth_bytes=b; g_att_store+=b;
                if (pass.depthAttachment.loadAction==MTLLoadActionLoad) g_att_load+=b;
                if (pass.depthAttachment.loadAction==MTLLoadActionLoad ||
                    (pass.stencilAttachment.texture && pass.stencilAttachment.loadAction==MTLLoadActionLoad)) live_read(t);
                else live_kill(t,place[16],place[17]);
                live_store(t,place[16],place[17],b);
            }
            if (!hold_clears()) { if (!flush_clears()) return 0; }
            else {
                /* Clears of these targets the pass could not take: another subresource or view. */
                for (uint32_t i=0;i<ncolor;i++) if (colors[i] && !settle((__bridge X2MetalResource *)d->targets[i])) return 0;
                if (!settle(depth)) return 0;
            }
            /* After the clears above: each is a pass of its own that runs first. */
            if (g_pp_capturing) {
                id<MTLTexture> t0=ncolor&&colors[0]?colors[0]:depth.texture;
                char label[136]; int at=snprintf(label,sizeof label,"draw %lux%lu",(unsigned long)t0.width,(unsigned long)t0.height);
                uint64_t sig=((uint64_t)t0.width<<40)^((uint64_t)t0.height<<24)^(depth?depth.texture.pixelFormat*131u:0);
                for (uint32_t i=0;i<ncolor;i++) if (colors[i]) {
                    at+=snprintf(label+at,sizeof label-at>0?sizeof label-at:0," c%u:%lu",i,(unsigned long)colors[i].pixelFormat);
                    sig=sig*1099511628211ull^colors[i].pixelFormat^i<<8;
                }
                if (depth) at+=snprintf(label+at,sizeof label-at>0?sizeof label-at:0," d:%lu%s",(unsigned long)depth.texture.pixelFormat,d24?"(d24)":"");
                const char *pk=ps?ps.key.UTF8String:"-";
                at+=snprintf(label+at,sizeof label-at>0?sizeof label-at:0," ps %.10s",pk);
                for (const char *q=pk;*q && q<pk+10;q++) sig=sig*31u+(uint8_t)*q;
                pp_render(pass,label,sig);
                if (pp_sequence() && g_pp_cur<g_pp_n) {
                    char *q=g_pp[g_pp_cur].targets; int n=0, cap=sizeof g_pp[0].targets;
                    for (uint32_t i=0;i<ncolor;i++) if (colors[i] && n<cap)
                        n+=snprintf(q+n,cap-n," c%u=%04x/%lu.%lu%c",i,(unsigned)((uintptr_t)texture_root(colors[i])>>6&0xffff),
                                    (unsigned long)place[2*i],(unsigned long)place[2*i+1],
                                    pass.colorAttachments[i].loadAction==MTLLoadActionLoad?'L':pass.colorAttachments[i].loadAction==MTLLoadActionClear?'C':'-');
                    if (depth && n<cap)
                        snprintf(q+n,cap-n," d=%04x/%lu.%lu%c",(unsigned)((uintptr_t)texture_root(depth.texture)>>6&0xffff),
                                 (unsigned long)place[16],(unsigned long)place[17],
                                 pass.depthAttachment.loadAction==MTLLoadActionLoad?'L':'C');
                }
            }
            if (!command()) return failed("could not allocate Metal command buffer");
            g_render=[g_cmd renderCommandEncoderWithDescriptor:pass];
            g_render_passes++;
            if (g_pp_capturing && g_pp_cur<g_pp_n) g_pp[g_pp_cur].draws++;
            else g_pp_cur=UINT32_MAX;
            if (!g_render) return failed("could not allocate Metal render encoder");
            memset(&g_rc,0,sizeof g_rc);
            for (uint32_t i=0;i<8;i++) g_render_colors[i]=i<ncolor?colors[i]:nil;
            g_render_depth=depth.texture; memcpy(g_render_place,place,sizeof place);
        }
        if (g_fi_on>0) { fi_note_pass(ps,colors,ncolor,depth_texture); fi_note_ui(ps,colors,ncolor); }
        __unsafe_unretained id<MTLRenderCommandEncoder> encoder=g_render;
        if (g_pp_capturing && g_pp_cur<g_pp_n) {
            char name[24]; snprintf(name,sizeof name,"%.10s/%.6s",ps?ps.key.UTF8String:"-",vs.key.UTF8String);
            uint64_t prims=(uint64_t)d->count*(d->instances?d->instances:1);
            if (d->topology==4) prims/=3;   /* triangle lists */
            pp_add_shader(g_pp[g_pp_cur].shaders,&g_pp[g_pp_cur].nshaders,name,1,prims);
        }
        if (d->depth_state.enable || d->depth_state.stencil_enable) g_pass_depth_used=YES;
        if ((d->depth_state.enable && d->depth_state.write_mask && !(d->depth_flags&1)) ||
            (d->depth_state.stencil_enable && d->depth_state.stencil_write_mask && !(d->depth_flags&2))) g_pass_depth_written=YES;
        if (ps) g_pass_colors_written|=cs->written;
        PHASE(3);
        {
            if (visibility) {
                uint32_t slot=g_visibility_next++%VISIBILITY_SLOTS;
                memset((uint8_t *)g_visibility.contents+slot*8,0,8);
                ((uint32_t *)g_occ_counts.contents)[slot]=0; g_occ_ours[slot]=occ_count;
                [encoder setVisibilityResultMode:MTLVisibilityResultModeCounting offset:slot*8];
                for (X2MetalQuery *q in g_active_queries) [q.slots appendBytes:&slot length:4];
                g_render_counting=YES;
            } else if (g_render_counting) {
                [encoder setVisibilityResultMode:MTLVisibilityResultModeDisabled offset:0]; g_render_counting=NO;
            }
            if (g_rc.pipeline!=(__bridge const void *)state) { [encoder setRenderPipelineState:state]; g_rc.pipeline=(__bridge const void *)state; }
            if (d24) {
                uint32_t slot=ps?[ps.interface[@"depth24_buffer"] unsignedIntValue]:0;
                if (slot>=31) return failed("D24 viewport binding out of range");
                /* D24's unit is 2^-24. The clamp bounds the total bias:
                 * positive is an upper bound, negative a lower bound, 0 none. */
                float clamp=raster->bias_clamp;
                float limits[8]={d->viewport.near_z,d->viewport.far_z,0,0,
                                 (float)raster->depth_bias*0x1p-24f,raster->slope_bias,
                                 clamp<0?clamp:-INFINITY,clamp>0?clamp:INFINITY};
                [encoder setFragmentBytes:limits length:sizeof limits atIndex:slot];
                if (slot<RC_BUFFERS) g_rc.buffers[X2_STAGE_FRAGMENT][slot]=NULL;
            }
            BOOL fixed=g_rc.valid;
            if (!fixed || g_rc.depth_state!=(__bridge const void *)ds) { [encoder setDepthStencilState:ds]; g_rc.depth_state=(__bridge const void *)ds; }
            if (!fixed || g_rc.stencil_ref!=d->stencil_ref) { [encoder setStencilReferenceValue:d->stencil_ref]; g_rc.stencil_ref=d->stencil_ref; }
            if (!fixed || memcmp(g_rc.blend,d->blend_factor,sizeof g_rc.blend)) {
                [encoder setBlendColorRed:d->blend_factor[0] green:d->blend_factor[1] blue:d->blend_factor[2] alpha:d->blend_factor[3]];
                memcpy(g_rc.blend,d->blend_factor,sizeof g_rc.blend);
            }
            for (uint32_t rest=mesh?0:entry->slotMask;rest;rest&=rest-1) {
                unsigned i=(unsigned)__builtin_ctz(rest);
                __unsafe_unretained X2MetalResource *buffer=(__bridge X2MetalResource *)vertex_buffer(d,i)->resource;
                __unsafe_unretained id<MTLBuffer> mb=nil; if (buffer) mb=buffer->_buffer;
                uint64_t offset=vertex_buffer(d,i)->offset+(classes[i]?(uint64_t)d->first_instance*vertex_buffer(d,i)->stride:0);
                if (!mb || offset>=buffer->bufferLength) return failed("vertex buffer offset out of range");
                buffer.useSerial=g_serial;
                unsigned at=(unsigned)slots[i];
                if (at<RC_BUFFERS && g_rc.buffers[X2_STAGE_VERTEX][at]==(__bridge const void *)mb) {
                    if (g_rc.offsets[X2_STAGE_VERTEX][at]!=offset) { [encoder setVertexBufferOffset:(NSUInteger)offset atIndex:at]; g_rc.offsets[X2_STAGE_VERTEX][at]=(NSUInteger)offset; }
                    else g_rc_skips++;
                    continue;
                }
                [encoder setVertexBuffer:mb offset:(NSUInteger)offset atIndex:at];
                if (at<RC_BUFFERS) { g_rc.buffers[X2_STAGE_VERTEX][at]=(__bridge const void *)mb; g_rc.offsets[X2_STAGE_VERTEX][at]=(NSUInteger)offset; }
            }
            if (entry->zeroIndex) stage_buffer(encoder,X2_STAGE_VERTEX,g_zero_constants,0,entry->zeroIndex);
            bind_resolved(encoder);
            if (mesh) for (int which=X2_STAGE_MESH_VS;which<=X2_STAGE_MESH_LAST;which++) stage_sizes(encoder,which);
            else stage_sizes(encoder,X2_STAGE_VERTEX);
            stage_sizes(encoder,X2_STAGE_FRAGMENT);
            if (occ_count) {
                uint32_t slot=(g_visibility_next-1)%VISIBILITY_SLOTS;   /* assigned just above for this draw */
                [encoder setFragmentBuffer:g_occ_counts offset:slot*4 atIndex:0];
                if (RC_BUFFERS>0) g_rc.buffers[X2_STAGE_FRAGMENT][0]=NULL;
            }
            x2_gpu_viewport v = d->viewport;
            MTLViewport viewport={v.x,v.y,v.width,v.height,v.near_z,v.far_z};
            if (!fixed || memcmp(&g_rc.viewport,&viewport,sizeof viewport)) { [encoder setViewport:viewport]; g_rc.viewport=viewport; }
            uint32_t winding=raster->front_ccw?MTLWindingCounterClockwise:MTLWindingClockwise, cull=raster->cull-1,
                     fill=raster->fill==2?MTLTriangleFillModeLines:MTLTriangleFillModeFill,
                     clip=raster->depth_clip?MTLDepthClipModeClip:MTLDepthClipModeClamp;
            if (!fixed || g_rc.winding!=winding) { [encoder setFrontFacingWinding:(MTLWinding)winding]; g_rc.winding=winding; }
            if (!fixed || g_rc.cull!=cull) { [encoder setCullMode:(MTLCullMode)cull]; g_rc.cull=cull; }
            if (!fixed || g_rc.fill!=fill) { [encoder setTriangleFillMode:(MTLTriangleFillMode)fill]; g_rc.fill=fill; }
            if (!fixed || g_rc.clip!=clip) { [encoder setDepthClipMode:(MTLDepthClipMode)clip]; g_rc.clip=clip; }
            /* D16 and D32F share D3D's bias unit; D24 applies it in the shader above. */
            BOOL hardware=depth && !d24;
            float bias[3]={hardware?(float)raster->depth_bias:0,hardware?raster->slope_bias:0,hardware?raster->bias_clamp:0};
            if (!fixed || memcmp(g_rc.bias,bias,sizeof bias)) {
                [encoder setDepthBias:bias[0] slopeScale:bias[1] clamp:bias[2]]; memcpy(g_rc.bias,bias,sizeof bias);
            }
            if (!raster->scissor) {
                MTLSize size=g_targets.size;
                scissor=(MTLScissorRect){0,0,size.width,size.height};
            }
            /* Diagnostic, X2_PROBE_TINY_SCISSOR=<n>: passes with at least n color
             * targets rasterize into one pixel, so their GPU time is vertex
             * work, tiling and attachment traffic; the difference from a normal
             * run is the pixel work.  Breaks the picture; measurement only. */
            static int tiny=-1;
            if (tiny<0) { const char *e=getenv("X2_PROBE_TINY_SCISSOR"); tiny=e?atoi(e):0; }
            if (tiny>0 && ncolor>=(uint32_t)tiny) scissor=(MTLScissorRect){0,0,1,1};
            if (!fixed || memcmp(&g_rc.scissor,&scissor,sizeof scissor)) { [encoder setScissorRect:scissor]; g_rc.scissor=scissor; }
            g_rc.valid=YES;
            /* StartInstanceLocation offsets IA data, not SV_InstanceID. Bias the
             * per-instance buffer origins and keep Metal's baseInstance at zero.
             * An indirect draw's arguments are only known to the GPU; both layouts
             * equal Metal's.  A nonzero StartInstanceLocation there also moves
             * instance_id, unlike D3D11 (not corrected). */
            if (mesh) {
                if (!draw_mesh(encoder,d,mesh,entry,mesh_args)) return 0;
                if (depth) depth.contentVersion++;
                return 1;
            }
            __unsafe_unretained X2MetalResource *args=(__bridge X2MetalResource *)d->indirect;
            if (args) {
                uint32_t need=d->indexed?20:16;
                if (!args->_buffer || d->indirect_offset%4 || (uint64_t)d->indirect_offset+need>args->bufferLength)
                    return failed("indirect draw arguments are out of the buffer");
                args.useSerial=g_serial;
            }
            if (d->indexed) {
                __unsafe_unretained X2MetalResource *indices=(__bridge X2MetalResource *)d->index_buffer;
                __unsafe_unretained id<MTLBuffer> ib=nil; if (indices) ib=indices->_buffer;
                NSUInteger unit=d->index_format==57?2:d->index_format==42?4:0;
                uint64_t offset=(uint64_t)d->index_offset+(uint64_t)d->start*unit, bytes=(uint64_t)d->count*unit;
                if (!unit || !ib || offset%unit || offset>indices->bufferLength || bytes>indices->bufferLength-offset)
                    return failed("index buffer range or format is invalid");
                indices.useSerial=g_serial;
                if (args) [encoder drawIndexedPrimitives:primitive indexType:unit==2?MTLIndexTypeUInt16:MTLIndexTypeUInt32 indexBuffer:ib
                    indexBufferOffset:(NSUInteger)offset indirectBuffer:args->_buffer indirectBufferOffset:d->indirect_offset];
                else [encoder drawIndexedPrimitives:primitive indexCount:d->count indexType:unit==2?MTLIndexTypeUInt16:MTLIndexTypeUInt32
                    indexBuffer:ib indexBufferOffset:(NSUInteger)offset instanceCount:d->instances baseVertex:d->base_vertex baseInstance:0];
            } else if (args) [encoder drawPrimitives:primitive indirectBuffer:args->_buffer indirectBufferOffset:d->indirect_offset];
            else [encoder drawPrimitives:primitive vertexStart:d->start vertexCount:d->count instanceCount:d->instances baseInstance:0];
        }
        if (depth) depth.contentVersion++;
        PHASE(4);
        return 1;
    }
}
/* GenerateMips: a blit-encoder mip chain over a same-format view of the
 * requested level and slice range (the approach DXMT uses), ordered with the
 * other commands of the open command buffer. */
static int generate_mips(void *handle, uint32_t format, uint32_t first_mip, uint32_t mips, uint32_t first_slice, uint32_t slices)
{
    BACKEND_LOCK;
    @autoreleasepool {
        X2MetalResource *r=(__bridge X2MetalResource *)handle;
        if (!r.texture || r.bcFallback || is_depth(r.texture)) return failed("GenerateMips needs a filterable color texture");
        if (r.desc.samples!=1) return failed("GenerateMips on a multisample texture");
        if (mips<2) return 1;
        MTLTextureType type=r.texture.textureType;
        BOOL cube=type==MTLTextureTypeCube || type==MTLTextureTypeCubeArray;
        NSUInteger total=r.texture.arrayLength*(cube?6:1);
        MTLPixelFormat pixel=pixel_format(format);
        if (pixel==MTLPixelFormatInvalid) pixel=r.texture.pixelFormat;
        if (first_mip+mips>r.texture.mipmapLevelCount || first_slice+slices>total) return failed("GenerateMips range is outside the texture");
        id<MTLTexture> target=r.texture;
        if (first_mip || mips!=r.texture.mipmapLevelCount || first_slice || slices!=total || pixel!=r.texture.pixelFormat) {
            if (cube) type=MTLTextureType2DArray;
            view_format_check(r.texture,pixel,"view");
            target=[r.texture newTextureViewWithPixelFormat:pixel textureType:type
                                                     levels:NSMakeRange(first_mip,mips) slices:NSMakeRange(first_slice,slices)];
            if (!target) return failed("GenerateMips view allocation failed");
        }
        id<MTLBlitCommandEncoder> blit=blit_encoder(); if (!blit) return 0;
        live_read(target); [blit generateMipmapsForTexture:target];
        [blit endEncoding];
        r.contentVersion++; return 1;
    }
}
/* ---- Compute ---- */
static MTLPixelFormat uav_scratch_format(uint8_t sampled)
{
    return sampled==X2_SAMPLED_UINT?MTLPixelFormatR32Uint:sampled==X2_SAMPLED_INT?MTLPixelFormatR32Sint:MTLPixelFormatR32Float;
}
/* A null UAV discards writes and reads zero: bind a private 1-texel scratch of
 * the declared type. */
static id<MTLTexture> null_uav(uint32_t dimension, uint8_t sampled)
{
    static NSMutableDictionary *cache; if (!cache) cache=[NSMutableDictionary dictionary];
    NSNumber *key=@(dimension*16+sampled);
    id<MTLTexture> t=cache[key]; if (t) return t;
    MTLTextureDescriptor *td=[MTLTextureDescriptor new];
    td.pixelFormat=uav_scratch_format(sampled); td.width=td.height=td.depth=1;
    td.usage=MTLTextureUsageShaderRead|MTLTextureUsageShaderWrite; td.storageMode=MTLStorageModePrivate;
    if (dimension==1) {
        id<MTLBuffer> b=[g_device newBufferWithLength:16 options:MTLResourceStorageModePrivate];
        td.textureType=MTLTextureTypeTextureBuffer; td.storageMode=MTLStorageModePrivate;
        t=[b newTextureWithDescriptor:td offset:0 bytesPerRow:4];
    } else {
        td.textureType=dimension==2?MTLTextureType1D:dimension==3?MTLTextureType1DArray:dimension==5?MTLTextureType2DArray:
                       dimension==8?MTLTextureType3D:MTLTextureType2D;
        t=[g_device newTextureWithDescriptor:td];
    }
    if (t) cache[key]=t;
    return t;
}
/* Buffer UAVs reach SPIR-V as R32 texel buffers, like buffer SRVs.  Structured
 * views start at FirstElement * stride, raw views (flag 1) at FirstElement * 4,
 * typed views at FirstElement * the element size of their format. */
static id<MTLTexture> uav_buffer_texture(X2MetalResource *r, const x2_gpu_texture_view *view, uint8_t sampled)
{
    if (!r.buffer) { failed("buffer UAV resource has no Metal storage"); return nil; }
    uint32_t element=r.desc.stride && !(view->first_slice&1)?r.desc.stride:4;
    if (view->format && !r.desc.stride) {
        MTLPixelFormat f=pixel_format(view->format);
        element=f==MTLPixelFormatR16Uint||f==MTLPixelFormatR16Sint||f==MTLPixelFormatR16Float?2:
                f==MTLPixelFormatR8Uint||f==MTLPixelFormatR8Sint||f==MTLPixelFormatR8Unorm?1:
                f==MTLPixelFormatRGBA32Uint||f==MTLPixelFormatRGBA32Sint||f==MTLPixelFormatRGBA32Float?16:
                f==MTLPixelFormatRG32Uint||f==MTLPixelFormatRG32Sint||f==MTLPixelFormatRG32Float?8:4;
    }
    NSUInteger offset=(NSUInteger)view->first_mip*element;
    if (offset>=r.buffer.length) { failed("buffer UAV first element exceeds the buffer"); return nil; }
    NSUInteger texels=(r.buffer.length-offset)/4;
    if (!texels) { failed("empty buffer UAV"); return nil; }
    MTLPixelFormat format=uav_scratch_format(sampled);
    NSUInteger align=[g_device minimumTextureBufferAlignmentForPixelFormat:format];
    if (align && offset%align) { failed("buffer UAV first element is not aligned for a Metal texture buffer"); return nil; }
    NSNumber *key=@((uint64_t)offset<<12 | 1u<<11 | (uint64_t)format<<2);
    if (!r.bufferTextures) r.bufferTextures=[NSMutableDictionary dictionary];
    id<MTLTexture> cached=r.bufferTextures[key]; if (cached) return cached;
    MTLTextureDescriptor *td=[MTLTextureDescriptor new];
    td.textureType=MTLTextureTypeTextureBuffer; td.pixelFormat=format;
    td.width=texels; td.height=1; td.depth=1; td.usage=MTLTextureUsageShaderRead|MTLTextureUsageShaderWrite;
    td.storageMode=r.buffer.storageMode;
    id<MTLTexture> texture=[r.buffer newTextureWithDescriptor:td offset:offset bytesPerRow:texels*4];
    if (!texture) { failed("buffer UAV texture view creation failed"); return nil; }
    r.bufferTextures[key]=texture; return texture;
}
/* Texture UAVs: one mip, the view's slices; 3D views cover the whole depth of
 * the mip (Metal cannot view a W-slice range). */
static id<MTLTexture> uav_texture(X2MetalResource *r, const x2_gpu_texture_view *view)
{
    if (!r.texture) { failed("texture UAV resource has no Metal texture"); return nil; }
    if (!(r.texture.usage&MTLTextureUsageShaderWrite)) { failed("texture UAV resource was not created with UAV binding"); return nil; }
    MTLTextureType type;
    switch (view->dimension) {
    case 2:type=MTLTextureType1D; break; case 3:type=MTLTextureType1DArray; break;
    case 4:type=MTLTextureType2D; break; case 5:type=MTLTextureType2DArray; break;
    case 8:type=MTLTextureType3D; break;
    default: failed("unsupported UAV dimension"); return nil;
    }
    if (view->first_mip>=r.texture.mipmapLevelCount) { failed("UAV mip slice out of range"); return nil; }
    NSUInteger slices=r.texture.textureType==MTLTextureType3D?1:r.texture.arrayLength;
    NSUInteger first=type==MTLTextureType3D?0:view->first_slice, count=type==MTLTextureType3D?1:view->slice_count;
    if (count==0xFFFFFFFFu || first+count>slices) count=slices>first?slices-first:0;
    if (!count) { failed("UAV slice range out of bounds"); return nil; }
    MTLPixelFormat format=pixel_format(view->format);
    /* A number: SRV views in the same dictionary have NSData keys.  Formats
     * are below 2^12, mips below 2^5, slices at most 2^12. */
    NSNumber *key=@((uint64_t)format | (uint64_t)type<<12 | (uint64_t)view->first_mip<<16 | (uint64_t)first<<24 | (uint64_t)count<<40);
    id<MTLTexture> t=r.srvViews[key]; if (t) return t;
    if (type==r.texture.textureType && format==r.texture.pixelFormat && !view->first_mip && r.texture.mipmapLevelCount==1 &&
        !first && count==slices) t=r.texture;
    else { view_format_check(r.texture,format,"uav"); t=[r.texture newTextureViewWithPixelFormat:format textureType:type levels:NSMakeRange(view->first_mip,1) slices:NSMakeRange(first,count)]; }
    if (!t) { failed("Metal UAV texture view creation failed"); return nil; }
    if (!r.srvViews) r.srvViews=[NSMutableDictionary dictionary];
    r.srvViews[key]=t; return t;
}
static int bind_uav(id encoder, X2MetalShader *shader, const x2_binding *binding, const x2_gpu_texture_view *uavs)
{
    const x2_gpu_texture_view *view=uavs+binding->slot;
    X2MetalResource *r=(__bridge X2MetalResource *)view->resource;
    id<MTLTexture> t;
    if (!r) {
        t=null_uav(binding->dimension,binding->sampled);
        trace_substitute(shader,NO,"null UAV",binding->slot,"scratch");
    } else {
        if (r->clears && !settle(r)) return 0;     /* only when resolving, before the encoder opens */
        t=binding->kind==X2_BIND_UAV_BUFFER?uav_buffer_texture(r,view,binding->sampled):uav_texture(r,view);
        if (!t) {
            char cause[160]; snprintf(cause,sizeof cause,"%s",g_error);
            snprintf(g_error,sizeof g_error,"UAV binding failed: shader=%s slot=%u: %s",shader.key.UTF8String,binding->slot,cause);
            return 0;
        }
        /* The dispatch writes: later CPU access and copies must see it. */
        r.useSerial=g_serial; r.writeSerial=g_serial; r.contentVersion++;
    }
    if (!t) return failed("null UAV scratch allocation failed");
    stage_texture(encoder,X2_STAGE_COMPUTE,t,binding->metal);
    if (binding->atomic!=UINT32_MAX && encoder) {
        /* The shader's atomics on this UAV address its memory as a device
         * buffer: the same MTLBuffer the texture buffer views, at its offset. */
        if (!t.buffer) return failed("buffer UAV with atomics has no backing buffer");
        [(id<MTLComputeCommandEncoder>)encoder setBuffer:t.buffer offset:t.bufferOffset atIndex:binding->atomic];
    }
    return 1;
}
static int dispatch_compute(const x2_gpu_dispatch *d)
{
    BACKEND_LOCK;
    @autoreleasepool {
        X2MetalShader *s=(__bridge X2MetalShader *)d->shader;
        if (!s.computePipeline) return failed("dispatch without a compute pipeline");
        X2MetalResource *args=(__bridge X2MetalResource *)d->indirect;
        if (d->indirect && (!args.buffer || d->indirect_offset%4 || d->indirect_offset+12>args.buffer.length))
            return failed("DispatchIndirect arguments are out of the buffer");
        /* Resolve every view first, as draws do: some views are produced with
         * blit encoders, which cannot start while the compute encoder is open. */
        g_draw_depth=nil;
        if (!bind_stage(nil,s,&d->cs,X2_STAGE_COMPUTE,d->uavs)) return 0;
        if (!hold_clears()) flush_clears();
        end_render();
        id<MTLComputeCommandEncoder> encoder;
        if (g_pp_capturing) {
            char label[136]; snprintf(label,sizeof label,"compute cs %.10s groups %ux%ux%u",s.key.UTF8String,
                                      d->groups[0],d->groups[1],d->groups[2]);
            uint64_t sig=0xC0C0000000000000ull;
            for (const char *q=s.key.UTF8String;q && *q;q++) sig=sig*31u+(uint8_t)*q;
            encoder=command()?pp_compute(g_cmd,label,sig):nil;
        } else encoder=[command() computeCommandEncoder];
        if (!encoder) return failed("compute encoder creation failed");
        int ok=1;
        @try {
            [encoder setComputePipelineState:s.computePipeline];
            ok=bind_stage(encoder,s,&d->cs,X2_STAGE_COMPUTE,d->uavs);
            if (ok && d->indirect) {
                [encoder dispatchThreadgroupsWithIndirectBuffer:args.buffer indirectBufferOffset:d->indirect_offset
                                         threadsPerThreadgroup:s.threadgroup];
                args.useSerial=g_serial;
            } else if (ok) {
                [encoder dispatchThreadgroups:MTLSizeMake(d->groups[0],d->groups[1],d->groups[2]) threadsPerThreadgroup:s.threadgroup];
            }
        } @finally {
            [encoder endEncoding];
        }
        return ok;
    }
}
/* ClearUnorderedAccessView{Uint,Float}: write the four values to every element
 * of the view with a small built-in kernel (texel buffers, 1D/2D arrays, 3D). */
static id<MTLComputePipelineState> clear_pipeline(NSString *name)
{
    static NSMutableDictionary *pipelines;
    id<MTLLibrary> library=builtin_library();
    if (!library) return nil;
    if (!pipelines) pipelines=[NSMutableDictionary dictionary];
    id<MTLComputePipelineState> p=pipelines[name]; if (p) return p;
    id<MTLFunction> f=[library newFunctionWithName:name];
    NSError *error=nil;
    p=f?[g_device newComputePipelineStateWithFunction:f error:&error]:nil;
    if (!p) { failed("UAV clear pipeline creation failed"); return nil; }
    pipelines[name]=p; return p;
}
/* DXGI format to the component type a UAV clear writes. */
static uint8_t dxgi_sampled(uint32_t format)
{
    switch (format) {
    case 3: case 7: case 12: case 17: case 25: case 30: case 36: case 42: case 52: case 57: case 62: return X2_SAMPLED_UINT;
    case 4: case 8: case 14: case 18: case 32: case 38: case 43: case 51: case 59: case 63: return X2_SAMPLED_INT;
    default: return X2_SAMPLED_FLOAT;
    }
}
static int clear_uav(const x2_gpu_texture_view *view, const uint32_t values[4], int is_float)
{
    BACKEND_LOCK;
    @autoreleasepool {
        X2MetalResource *r=(__bridge X2MetalResource *)view->resource;
        if (!r) return 1;
        BOOL buffer=view->dimension==1;
        /* Raw and structured buffers are R32 texel buffers of uint. */
        uint8_t sampled=buffer&&(r.desc.stride||(view->first_slice&1)||!view->format)?X2_SAMPLED_UINT:dxgi_sampled(view->format);
        id<MTLTexture> t=buffer?uav_buffer_texture(r,view,sampled):uav_texture(r,view);
        if (!t) return 0;
        if (!buffer && t.textureType!=MTLTextureType3D) {
            /* The clear kernels take arrays; view a plain 1D/2D texture as one. */
            MTLTextureType arrayType=t.textureType==MTLTextureType1D||t.textureType==MTLTextureType1DArray?
                                     MTLTextureType1DArray:MTLTextureType2DArray;
            if (t.textureType!=arrayType)
                t=[t newTextureViewWithPixelFormat:t.pixelFormat textureType:arrayType levels:NSMakeRange(0,1) slices:NSMakeRange(0,1)];
            if (!t) return failed("UAV clear array view creation failed");
        }
        NSString *suffix=sampled==X2_SAMPLED_UINT?@"uint":sampled==X2_SAMPLED_INT?@"int":@"float";
        NSString *shape=buffer?@"buf":t.textureType==MTLTextureType1DArray?@"1d":t.textureType==MTLTextureType3D?@"3d":@"2d";
        id<MTLComputePipelineState> p=clear_pipeline([NSString stringWithFormat:@"x2_clear_%@_%@",shape,suffix]);
        if (!p) return 0;
        /* ClearUnorderedAccessViewUint on a float format converts each value;
         * ClearUnorderedAccessViewFloat on an integer format does the reverse. */
        uint32_t data[4];
        for (int i=0;i<4;i++) {
            float f; memcpy(&f,&values[i],4);
            if (sampled==X2_SAMPLED_FLOAT) { float v=is_float?f:(float)values[i]; memcpy(&data[i],&v,4); }
            else data[i]=is_float?(uint32_t)(int64_t)f:values[i];
        }
        NSUInteger w=t.width, h=buffer?1:t.textureType==MTLTextureType1DArray?t.arrayLength:t.height;
        NSUInteger z=buffer||t.textureType==MTLTextureType1DArray?1:t.textureType==MTLTextureType3D?t.depth:t.arrayLength;
        flush_clears();
        end_render();
        id<MTLComputeCommandEncoder> encoder=[command() computeCommandEncoder];
        if (!encoder) return failed("compute encoder creation failed");
        [encoder setComputePipelineState:p];
        [encoder setTexture:t atIndex:0];
        [encoder setBytes:data length:sizeof data atIndex:0];
        MTLSize group=buffer?MTLSizeMake(64,1,1):MTLSizeMake(8,8,1);
        [encoder dispatchThreads:MTLSizeMake(w,h,z) threadsPerThreadgroup:group];
        [encoder endEncoding];
        r.useSerial=g_serial; r.writeSerial=g_serial; r.contentVersion++;
        return 1;
    }
}

static const x2_gpu_api API = { "Metal", create_resource, destroy_storage, upload, download, copy_resource,
                               clear_color, present, load_shader, destroy_resource, create_layout, create_sampler, draw, last_error, clear_depth,
                               create_query, destroy_query, begin_query, end_query, read_query, generate_mips,
                               dispatch_compute, clear_uav, take_perf,
                               buffer_version, use_version, version_contents, hold_version,
                               constant_span, take_chunk, hold_chunk, use_constants };
/* Called on the UI thread before guest startup. */
int x2_metal_attach_layer(void *layer)
{
    X2_ENV_ONCE(fps_limit, "X2_FPS_LIMIT");
    g_min_frame_s = fps_limit && atoi(fps_limit) > 0 ? 1.0 / atoi(fps_limit) : 0;
    X2_ENV_ONCE(readback, "X2_READBACK_TRACE");
    g_readback_trace = readback && !strcmp(readback, "1");
    X2_ENV_ONCE(gfx_trace, "X2_GFX_TRACE");
    g_phase_on = gfx_trace && gfx_trace[0]=='1';
    pthread_mutexattr_t attr; pthread_mutexattr_init(&attr); pthread_mutexattr_settype(&attr,PTHREAD_MUTEX_RECURSIVE);
    pthread_mutex_init(&g_lock,&attr); pthread_mutexattr_destroy(&attr);
    clear_metal_cache();
    g_device = MTLCreateSystemDefaultDevice(); g_queue = [g_device newCommandQueue]; watch_background();
    g_frames=[NSMutableArray array];
    g_pipelines=[NSMutableDictionary dictionary]; g_depth_states=[NSMutableDictionary dictionary];
    g_present_pipeline=nil;
    g_null_textures=[NSMutableDictionary dictionary]; g_null_traced=[NSMutableSet set];
    g_null_buffers=[NSMutableDictionary dictionary];
    if (!g_device || !g_queue) return failed("Metal device/command queue unavailable");
    /* D3D11 limit: 4096 float4 constants. */
    g_zero_constants=[g_device newBufferWithLength:65536 options:MTLResourceStorageModeShared];
    if (!g_zero_constants) return failed("zero constant buffer allocation failed");
    /* Every render pass carries the visibility buffer, so queries can start inside a shared encoder. */
    g_visibility=[g_device newBufferWithLength:VISIBILITY_SLOTS*8 options:MTLResourceStorageModeShared];
    if (!g_visibility) return failed("visibility buffer allocation failed");
    g_occ_counts=[g_device newBufferWithLength:VISIBILITY_SLOTS*4 options:MTLResourceStorageModeShared];
    if (!g_occ_counts) return failed("occlusion count buffer allocation failed");
    warm_pipelines();
    pp_init();
    memset(g_zero_constants.contents,0,65536);
    /* D3D11 default sampler state: trilinear, clamp, LOD range unbounded
     * (Metal clamps the lower bound at 0), no anisotropy or comparison. */
    MTLSamplerDescriptor *sd=[MTLSamplerDescriptor new];
    sd.minFilter=sd.magFilter=MTLSamplerMinMagFilterLinear; sd.mipFilter=MTLSamplerMipFilterLinear;
    sd.sAddressMode=sd.tAddressMode=sd.rAddressMode=MTLSamplerAddressModeClampToEdge;
    sd.lodMinClamp=0; sd.lodMaxClamp=FLT_MAX;
    g_default_sampler=[g_device newSamplerStateWithDescriptor:sd];
    if (!g_default_sampler) return failed("default sampler creation failed");
    g_layer = (__bridge CAMetalLayer *)layer; g_layer.device = g_device;
    g_layer.pixelFormat = MTLPixelFormatBGRA8Unorm; g_layer.framebufferOnly = NO;
    /* The drawable has the backbuffer size; keep its aspect ratio in any view orientation. */
    g_layer.contentsGravity = kCAGravityResizeAspect;
    x2_gpu_install(&API); return 1;
}
