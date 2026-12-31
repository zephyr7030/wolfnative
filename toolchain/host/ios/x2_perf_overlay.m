#import "x2_perf_overlay.h"
#include "x2_perf.h"
#include <os/proc.h>
#include <mach/mach.h>
#include <stdatomic.h>
#include <sys/resource.h>

/* Performance view: a small panel in the top-right corner that never takes
 * touches.  It shows frame rate, frame time (P50/P95) with a graph of the last
 * frames, GPU time, CPU use and memory.  Shown or hidden from the in-game menu
 * (x2_perf_overlay_show); X2_PERF_OVERLAY=1 shows it from the start.  The
 * detailed counters (uploads, commits, waits) go to x2_perf.csv with
 * X2_PERF_CAPTURE=1 instead of the screen. */

static UIColor *perf_color(void)
{
    return [UIColor colorWithRed:.50 green:1 blue:.72 alpha:1];
}

@interface X2FrameGraph : UIView
- (void)showFrames:(const x2_perf_snapshot *)stats;
@end

@implementation X2FrameGraph {
    float _ms[X2_PERF_WINDOW], _limit;
    unsigned _count;
}
- (void)showFrames:(const x2_perf_snapshot *)stats
{
    _count = stats->count;
    memcpy(_ms, stats->frame_ms, _count * sizeof *_ms);
    _limit = fmax(33.34, stats->p95_ms * 1.25);
    [self setNeedsDisplay];
}
- (void)drawRect:(CGRect)rect
{
    CGContextRef ctx = UIGraphicsGetCurrentContext();
    CGFloat width = self.bounds.size.width, height = self.bounds.size.height - 2;
    /* Guides at 60 and 30 fps. */
    CGContextSetStrokeColorWithColor(ctx, [UIColor colorWithWhite:1 alpha:.18].CGColor);
    for (int i = 0; i < 2; ++i) {
        CGFloat guide = 1 + height * (1 - (i ? 33.33 : 16.67) / _limit);
        CGContextMoveToPoint(ctx, 0, guide);
        CGContextAddLineToPoint(ctx, width, guide);
    }
    CGContextStrokePath(ctx);
    if (!_count) return;
    CGContextSetStrokeColorWithColor(ctx, perf_color().CGColor);
    CGContextSetLineWidth(ctx, 1.25);
    CGFloat step = width / (X2_PERF_WINDOW - 1);
    for (unsigned i = 0; i < _count; ++i) {
        CGFloat x = width - (_count - 1 - i) * step;
        CGFloat y = 1 + height * (1 - fminf(1, _ms[i] / _limit));
        if (i) CGContextAddLineToPoint(ctx, x, y);
        else CGContextMoveToPoint(ctx, x, y);
    }
    CGContextStrokePath(ctx);
}
@end

@interface X2PerfPanel : NSObject
- (instancetype)initInView:(UIView *)parent touchPad:(BOOL)touchPad;
- (void)setShown:(BOOL)shown;
- (void)showFPS:(NSString *)fps lines:(NSArray<NSString *> *)lines graph:(const x2_perf_snapshot *)stats;
@end

@implementation X2PerfPanel {
    UIStackView *_panel;
    UILabel *_fps;
    NSArray<UILabel *> *_lines;
    X2FrameGraph *_graph;
}
- (UILabel *)labelWithFont:(UIFont *)font color:(UIColor *)color
{
    UILabel *label = [UILabel new];
    label.font = font;
    label.textColor = color;
    return label;
}
- (instancetype)initInView:(UIView *)parent touchPad:(BOOL)touchPad
{
    if (!(self = [super init])) return nil;
    _fps = [self labelWithFont:[UIFont monospacedDigitSystemFontOfSize:15 weight:UIFontWeightSemibold] color:perf_color()];
    _fps.text = @"-- FPS";
    UIFont *small = [UIFont monospacedSystemFontOfSize:11 weight:UIFontWeightMedium];
    UIColor *text = [UIColor colorWithWhite:.95 alpha:1];
    _lines = @[[self labelWithFont:small color:text], [self labelWithFont:small color:text], [self labelWithFont:small color:text]];
    _graph = [X2FrameGraph new];
    _graph.backgroundColor = [UIColor colorWithWhite:1 alpha:.045];
    _graph.opaque = NO;
    _panel = [[UIStackView alloc] initWithArrangedSubviews:@[_fps, _lines[0], _lines[1], _lines[2], _graph]];
    _panel.axis = UILayoutConstraintAxisVertical;
    _panel.spacing = 3;
    [_panel setCustomSpacing:6 afterView:_lines.lastObject];
    _panel.layoutMargins = UIEdgeInsetsMake(8, 10, 8, 10);
    _panel.layoutMarginsRelativeArrangement = YES;
    _panel.backgroundColor = [UIColor colorWithWhite:.045 alpha:.82];
    _panel.layer.cornerRadius = 8;
    _panel.translatesAutoresizingMaskIntoConstraints = NO;
    _panel.userInteractionEnabled = NO;
    _panel.isAccessibilityElement = YES;
    _panel.accessibilityLabel = @"Performance";
    _panel.hidden = YES;
    [parent addSubview:_panel];
    UILayoutGuide *safe = parent.safeAreaLayoutGuide;
    NSLayoutXAxisAnchor *right = safe.trailingAnchor;
    CGFloat inset = -10;
    if (touchPad) {
        /* Keep clear of the right-hand pad buttons. */
        UILayoutGuide *padSpace = [UILayoutGuide new];
        [parent addLayoutGuide:padSpace];
        [NSLayoutConstraint activateConstraints:@[
            [padSpace.leadingAnchor constraintEqualToAnchor:parent.leadingAnchor],
            [padSpace.widthAnchor constraintEqualToAnchor:parent.widthAnchor multiplier:.775],
            [padSpace.topAnchor constraintEqualToAnchor:parent.topAnchor],
            [padSpace.heightAnchor constraintEqualToConstant:0],
        ]];
        right = padSpace.trailingAnchor;
        inset = 0;
    }
    [NSLayoutConstraint activateConstraints:@[
        [_panel.topAnchor constraintEqualToAnchor:safe.topAnchor constant:6],
        [_panel.trailingAnchor constraintEqualToAnchor:right constant:inset],
        [_panel.widthAnchor constraintEqualToConstant:232],
        [_graph.heightAnchor constraintEqualToConstant:30],
    ]];
    return self;
}
- (void)setShown:(BOOL)shown
{
    _panel.hidden = !shown;
}
- (void)showFPS:(NSString *)fps lines:(NSArray<NSString *> *)lines graph:(const x2_perf_snapshot *)stats
{
    if (_panel.hidden) return;
    _fps.text = fps;
    for (NSUInteger i = 0; i < _lines.count; ++i) _lines[i].text = i < lines.count ? lines[i] : @"";
    _panel.accessibilityValue = fps;
    [_graph showFrames:stats];
}
@end

static void sample_process(uint64_t now, uint64_t *lastTime, double *lastCPU)
{
    task_vm_info_data_t info;
    mach_msg_type_number_t count = TASK_VM_INFO_COUNT;
    if (task_info(mach_task_self(), TASK_VM_INFO, (task_info_t)&info, &count) != KERN_SUCCESS) return;
    struct rusage usage;
    double cores = 0;
    if (!getrusage(RUSAGE_SELF, &usage)) {
        double total = usage.ru_utime.tv_sec + usage.ru_stime.tv_sec +
            (usage.ru_utime.tv_usec + usage.ru_stime.tv_usec) * 1e-6;
        if (*lastTime && now > *lastTime) cores = (total - *lastCPU) * 1e9 / (now - *lastTime);
        *lastCPU = total;
        *lastTime = now;
    }
    x2_perf_set_process(info.phys_footprint, os_proc_available_memory(), cores);
    x2_perf_set_thermal((int)[NSProcessInfo processInfo].thermalState);
}

/* Samples on its own thread while the panel is shown or a capture runs, so the
 * game threads only pay for the counters. */
@interface X2PerfMonitor : NSObject
- (instancetype)initInView:(UIView *)view panel:(BOOL)panel shown:(BOOL)shown touchPad:(BOOL)touchPad record:(BOOL)record;
@property(nonatomic, readonly) BOOL shown;
@property(nonatomic, readonly) BOOL hasPanel;
- (void)setShown:(BOOL)shown;
@end

@implementation X2PerfMonitor {
    NSCondition *_state;
    X2PerfPanel *_panel;
    BOOL _shown, _record, _background;
    enum x2_perf_mode _effective;
    unsigned _revision;
    _Atomic BOOL _updateQueued;
}
- (BOOL)shown { return _shown; }
- (BOOL)hasPanel { return _panel != nil; }
- (void)updateMode
{
    _effective = _background || !(_shown || _record) ? X2_PERF_OFF : X2_PERF_FULL;
    x2_perf_set_mode(_effective);
    ++_revision;
    [_state signal];
}
- (void)setShown:(BOOL)shown
{
    if (!_panel) return;
    [_panel setShown:shown];
    [_state lock];
    _shown = shown;
    [self updateMode];
    [_state unlock];
}
- (void)backgroundChanged:(NSNotification *)note
{
    [_state lock];
    _background = [note.name isEqualToString:UIApplicationDidEnterBackgroundNotification];
    [self updateMode];
    [_state unlock];
}
- (instancetype)initInView:(UIView *)view panel:(BOOL)panel shown:(BOOL)shown touchPad:(BOOL)touchPad record:(BOOL)record
{
    if (!(self = [super init])) return nil;
    _state = [NSCondition new];
    _record = record;
    if (panel) {
        _panel = [[X2PerfPanel alloc] initInView:view touchPad:touchPad];
        _shown = shown;
        [_panel setShown:shown];
    }
    [self updateMode];
    NSNotificationCenter *events = NSNotificationCenter.defaultCenter;
    [events addObserver:self selector:@selector(backgroundChanged:) name:UIApplicationDidEnterBackgroundNotification object:nil];
    [events addObserver:self selector:@selector(backgroundChanged:) name:UIApplicationWillEnterForegroundNotification object:nil];
    NSThread *thread = [[NSThread alloc] initWithTarget:self selector:@selector(monitorMain:) object:nil];
    thread.name = @"X2 Performance Monitor";
    thread.qualityOfService = NSQualityOfServiceUtility;
    [thread start];
    return self;
}
- (void)publish:(unsigned)revision
{
    if (atomic_exchange_explicit(&_updateQueued, YES, memory_order_relaxed)) return;
    x2_perf_snapshot s = {0};
    x2_perf_read(&s);
    /* The present timestamps come from x2_win64_monotonic_ns (mach_absolute_time, which stops while the
     * device sleeps); CLOCK_MONOTONIC keeps counting, so after a sleep it never matched them. */
    uint64_t now = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
    BOOL active = s.fps > 0 && now - s.last_present_ns < UINT64_C(2000000000);
    double gib = 1073741824.0;
    NSString *fps = active ? [NSString stringWithFormat:@"%.1f FPS", s.fps] : @"-- FPS";
    NSArray<NSString *> *lines = @[
        active ? [NSString stringWithFormat:@"Frame  P50 %.1f  P95 %.1f ms", s.p50_ms, s.p95_ms] : @"Frame  waiting",
        [NSString stringWithFormat:@"GPU %.1f ms   CPU %.1f cores", s.gpu_ms, s.cpu_cores],
        /* phys_footprint (what iOS counts against the app) and, of it, Metal resources. footprint +
         * os_proc_available_memory came to the device's whole RAM on iPad M5, so it is no budget. */
        [NSString stringWithFormat:@"Mem %.2f GiB  (Metal %.2f)", s.footprint_bytes / gib, s.metal_bytes / gib],
    ];
    dispatch_async(dispatch_get_main_queue(), ^{
        if (self->_revision == revision) [self->_panel showFPS:fps lines:lines graph:&s];
        atomic_store_explicit(&self->_updateQueued, NO, memory_order_relaxed);
    });
}
- (void)monitorMain:(id)unused
{
    uint64_t lastTime = 0, nextProcess = 0;
    double lastCPU = 0;
    for (;;) @autoreleasepool {
        [_state lock];
        if (_effective == X2_PERF_OFF) {
            [_state unlock];
            if (_record) x2_perf_drain_capture();
            [_state lock];
            while (_effective == X2_PERF_OFF) [_state wait];
            lastTime = nextProcess = 0;
        }
        BOOL shown = _shown;
        unsigned revision = _revision;
        [_state unlock];

        uint64_t now = clock_gettime_nsec_np(CLOCK_UPTIME_RAW);
        if (now >= nextProcess) {
            sample_process(now, &lastTime, &lastCPU);
            nextProcess = now + UINT64_C(1000000000);
        }
        if (_record) x2_perf_drain_capture();
        if (shown) [self publish:revision];

        [_state lock];
        if (revision == _revision) [_state waitUntilDate:[NSDate dateWithTimeIntervalSinceNow:.25]];
        [_state unlock];
    }
}
@end

static X2PerfMonitor *g_monitor;

void x2_perf_overlay_start(UIView *view, NSString *documents, BOOL hasMetal, BOOL touchPad)
{
    const char *setting = getenv("X2_PERF_OVERLAY"), *capture = getenv("X2_PERF_CAPTURE");
    BOOL record = capture && !strcmp(capture, "1");
    if (record && !x2_perf_capture([documents stringByAppendingPathComponent:@"x2_perf.csv"].fileSystemRepresentation)) {
        perror("x2_perf.csv");
        record = NO;
    }
    if (!hasMetal && !record) return;
    g_monitor = [[X2PerfMonitor alloc] initInView:view panel:hasMetal shown:setting && !strcmp(setting, "1")
                                         touchPad:touchPad record:record];
}

BOOL x2_perf_overlay_available(void) { return g_monitor.hasPanel; }
BOOL x2_perf_overlay_shown(void) { return g_monitor.shown; }
void x2_perf_overlay_show(BOOL show) { [g_monitor setShown:show]; }
