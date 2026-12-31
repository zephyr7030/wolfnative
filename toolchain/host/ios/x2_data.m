#import "x2_data.h"
#include "x2_unpack.h"
#include <stdlib.h>

NSString *x2_text(NSString *zh, NSString *en)
{
    return [NSLocale.preferredLanguages.firstObject hasPrefix:@"zh"] ? zh : en;
}

static NSString *documents(void) { return NSSearchPathForDirectoriesInDomains(NSDocumentDirectory, NSUserDomainMask, YES).firstObject; }
static NSString *assets(void) { return [documents() stringByAppendingPathComponent:@"assets"]; }

static char *decode_name(const char *bytes, uint32_t n)
{
    NSData *data = [NSData dataWithBytes:bytes length:n];
    NSString *s = [[NSString alloc] initWithData:data encoding:CFStringConvertEncodingToNSStringEncoding(kCFStringEncodingGB_18030_2000)]
        ?: [[NSString alloc] initWithData:data encoding:NSWindowsCP1252StringEncoding];
    return s.length ? strdup(s.UTF8String) : NULL;
}
static uint64_t available(const char *dest)
{
    NSNumber *n = nil;
    [[NSURL fileURLWithPath:@(dest)] getResourceValue:&n forKey:NSURLVolumeAvailableCapacityForImportantUsageKey error:NULL];
    uint64_t reserve = 256u << 20;
    return !n ? UINT64_MAX : n.unsignedLongLongValue > reserve ? n.unsignedLongLongValue - reserve : 0;
}
static const char **strings(NSArray<NSString *> *a)
{
    const char **p = calloc(a.count + 1, sizeof *p);
    for (NSUInteger i = 0; p && i < a.count; i++) p[i] = a[i].UTF8String;
    return p;
}

@interface X2Data ()
@property(nonatomic) BOOL present, busy;
@property(nonatomic) float progress;
@property(nonatomic, copy) NSString *problem;
@property(nonatomic, copy) NSString *program;
@property(nonatomic, copy) NSArray<NSString *> *names, *exclude;
@property(nonatomic, strong) NSTimer *timer;
@property(nonatomic, copy) NSString *seen;                  /* the archive with its size and date at the last look */
@property(nonatomic, strong) NSMutableSet<NSString *> *refused;     /* those not taken, in the same form */
@property(nonatomic) CFTimeInterval told;
@end

static void unpack_progress(void *context, uint64_t done, uint64_t total)
{
    X2Data *d = (__bridge X2Data *)context;
    CFTimeInterval now = CACurrentMediaTime();
    if (now - d.told < 0.2 && done < total) return;
    d.told = now;
    float p = total ? (float)((double)done / (double)total) : 1;
    dispatch_async(dispatch_get_main_queue(), ^{ d.progress = p; if (d.changed) d.changed(); });
}

@implementation X2Data
+ (instancetype)dataOfProgram
{
    NSString *path = [NSBundle.mainBundle pathForResource:@"data" ofType:@"json" inDirectory:@"x2"];
    NSData *json = path ? [NSData dataWithContentsOfFile:path] : nil;
    NSDictionary *d = json ? [NSJSONSerialization JSONObjectWithData:json options:0 error:NULL] : nil;
    if (![d isKindOfClass:NSDictionary.class] || ![d[@"names"] count]) return nil;
    X2Data *data = [X2Data new];
    data.refused = [NSMutableSet set];
    data.program = d[@"program"]; data.names = d[@"names"]; data.exclude = d[@"exclude"];
    [NSFileManager.defaultManager createDirectoryAtPath:assets() withIntermediateDirectories:YES attributes:nil error:NULL];    /* Files hides an empty folder */
    [data look];
    return data;
}
+ (NSString *)guide
{
    NSString *app = [NSBundle.mainBundle objectForInfoDictionaryKey:@"CFBundleDisplayName"], *device = UIDevice.currentDevice.model;
    return [NSString stringWithFormat:x2_text(
        @"1. 在电脑上用构建器导出资源包，或将整个游戏文件夹压缩为 zip。\n"
         "2. 将资源包放入“文件”App 的“我的 %@”›“%@”。\n"
         "3. 停留在本页，资源包将自动解压，完成后删除。",
        @"1. On the computer, export a data package from the builder, or compress the whole game folder as a zip.\n"
         "2. Put it into On My %@ › %@ in the Files app.\n"
         "3. Stay on this page: the package is extracted by itself and then deleted."), device, app];
}
+ (void)openFolder
{
    NSURLComponents *c = [NSURLComponents new];
    c.scheme = @"shareddocuments"; c.host = @""; c.path = documents();
    [UIApplication.sharedApplication openURL:c.URL options:@{} completionHandler:nil];
}
- (NSString *)status
{
    if (self.busy) return [NSString stringWithFormat:x2_text(@"正在解压 %d%%", @"Extracting %d%%"), (int)(self.progress * 100)];
    return self.present ? x2_text(@"已导入", @"Imported") : x2_text(@"未导入", @"Not imported");
}
- (void)watch
{
    __weak X2Data *weak = self;
    self.timer = [NSTimer scheduledTimerWithTimeInterval:1 repeats:YES block:^(NSTimer *t) { (void)t; [weak look]; }];
}
- (void)stop { [self.timer invalidate]; self.timer = nil; }

- (void)look
{
    if (self.busy) return;
    NSFileManager *fm = NSFileManager.defaultManager;
    NSMutableSet *there = [NSMutableSet set];
    for (NSString *n in [fm contentsOfDirectoryAtPath:assets() error:NULL]) [there addObject:n.lowercaseString];
    BOOL all = YES;
    for (NSString *n in self.names) if (![there containsObject:n.lowercaseString]) all = NO;

    NSString *archive = nil, *mark = nil;
    for (NSString *folder in @[documents(), assets()])
        for (NSString *n in [[fm contentsOfDirectoryAtPath:folder error:NULL] sortedArrayUsingSelector:@selector(compare:)]) {
            if (archive || [n hasPrefix:@"."] || [n.pathExtension caseInsensitiveCompare:@"zip"] != NSOrderedSame) continue;
            NSString *path = [folder stringByAppendingPathComponent:n];
            NSDictionary *a = [fm attributesOfItemAtPath:path error:NULL];
            if (![a.fileType isEqualToString:NSFileTypeRegular] || [self.names containsObject:n]) continue;       /* a zip that is the program's own */
            NSString *m = [NSString stringWithFormat:@"%@ %llu %f", path, a.fileSize, a.fileModificationDate.timeIntervalSince1970];
            if ([self.refused containsObject:m]) continue;
            archive = path; mark = m;
        }
    /* taken once it stays the same from one look to the next: before, it is still being copied */
    BOOL ready = mark && [mark isEqualToString:self.seen];
    self.seen = mark;
    if (all != self.present) { self.present = all; if (self.changed) self.changed(); }
    if (ready && self.timer) [self unpack:archive mark:mark];
}

- (void)unpack:(NSString *)archive mark:(NSString *)mark
{
    self.busy = YES; self.progress = 0; self.problem = nil; self.told = 0;
    if (self.changed) self.changed();
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        const char **names = strings(self.names), **exclude = strings(self.exclude);
        x2_unpack_options o = { .program = self.program.UTF8String, .names = names, .name_count = (unsigned)self.names.count,
                                .exclude = exclude, .exclude_count = (unsigned)self.exclude.count, .decode = decode_name,
                                .available = available, .progress = unpack_progress, .context = (__bridge void *)self };
        CFTimeInterval start = CACurrentMediaTime();
        int r = names && exclude ? x2_unpack(archive.fileSystemRepresentation, assets().fileSystemRepresentation, &o) : X2_UNPACK_READ;
        free(names); free(exclude);
        fprintf(stderr, "x2 data: %s: %s (%d), %.1f s\n", archive.lastPathComponent.UTF8String, r ? "not taken" : "extracted", r, CACurrentMediaTime() - start);
        if (!r) [NSFileManager.defaultManager removeItemAtPath:archive error:NULL];
        dispatch_async(dispatch_get_main_queue(), ^{
            self.busy = NO; self.seen = nil;
            if (r) [self.refused addObject:mark];
            self.problem = r ? [NSString stringWithFormat:@"%@：%@", archive.lastPathComponent, [X2Data reason:r]] : nil;
            [self look];
            if (self.changed) self.changed();
        });
    });
}
+ (NSString *)reason:(int)r
{
    switch (r) {
    case X2_UNPACK_INCOMPLETE: return x2_text(@"不完整，请等待复制完成或重新放入；不支持分卷。", @"incomplete. Wait until it is copied, or put it in again; split archives are not supported.");
    case X2_UNPACK_DAMAGED: return x2_text(@"已损坏，请重新放入。", @"damaged. Put it in again.");
    case X2_UNPACK_ENCRYPTED: return x2_text(@"设有密码，请去除密码后重新压缩。", @"has a password. Compress it again without one.");
    case X2_UNPACK_METHOD: return x2_text(@"压缩方式不受支持，请使用普通 zip。", @"uses an unsupported method. Use a plain zip.");
    case X2_UNPACK_FOREIGN: return x2_text(@"其中没有此游戏的数据。", @"holds no data of this game.");
    case X2_UNPACK_SPACE: return x2_text(@"存储空间不足，请清理后重新打开本应用。", @"not enough storage. Free some, then open this app again.");
    default: return x2_text(@"无法读取或写入，请重新打开本应用后再试。", @"cannot be read or written. Open this app again and retry.");
    }
}
@end
