#import "x2_launcher.h"
#import "x2_data.h"
#import "x2_notice.h"
#include <stdlib.h>
#include <string.h>

/* One row of x2/launcher.json (see tools/shell_settings.py). */
@interface X2Setting : NSObject
@property(nonatomic, copy) NSString *env, *kind, *section, *label, *note, *def, *on, *off;
@property(nonatomic, copy) NSArray<NSArray<NSString *> *> *options;
@property(nonatomic, copy) NSString *file;             /* id of a config file it is written into, or nil */
@property(nonatomic, copy) NSArray<NSString *> *keys;  /* that file's elements it sets */
@property(nonatomic) double min, max, step;
@property(nonatomic) BOOL fixed;   /* already in the environment: shown, not changed */
@end
@implementation X2Setting
- (BOOL)accepts:(NSString *)v
{
    if ([self.kind isEqualToString:@"toggle"]) return [v isEqualToString:self.on] || [v isEqualToString:self.off];
    if ([self.kind isEqualToString:@"choice"]) {
        for (NSArray<NSString *> *o in self.options) if ([o[0] isEqualToString:v]) return YES;
        return NO;
    }
    double n = v.doubleValue;
    return v.length && isfinite(n) && n >= self.min && n <= self.max;
}
- (BOOL)isDefault:(NSString *)v
{
    if ([self.kind isEqualToString:@"range"]) return fabs(v.doubleValue - self.def.doubleValue) < 1e-6;
    return [v isEqualToString:self.def];
}
@end

static NSString *saved_key(X2Setting *s) { return [@"x2.launcher." stringByAppendingString:s.env]; }

/* The game's own config files the shell rewrites (launcher.json "files"). */
static NSArray<NSDictionary *> *g_files;

static NSArray<X2Setting *> *load_settings(void)
{
    NSString *path = [NSBundle.mainBundle pathForResource:@"launcher" ofType:@"json" inDirectory:@"x2"];
    NSData *data = path ? [NSData dataWithContentsOfFile:path] : nil;
    NSDictionary *root = data ? [NSJSONSerialization JSONObjectWithData:data options:0 error:NULL] : nil;
    if (![root isKindOfClass:NSDictionary.class]) {
        fprintf(stderr, "x2 launcher: no settings list in the app (x2/launcher.json)\n");
        return @[];
    }
    NSMutableArray *list = [NSMutableArray array];
    g_files = [root[@"files"] isKindOfClass:NSArray.class] ? root[@"files"] : @[];
    /* The profile's fixed environment ([shell.env]): build constants generic
     * code reads.  A value already set (x2_env.txt, a debugger) wins. */
    NSDictionary<NSString *, NSString *> *env = [root[@"env"] isKindOfClass:NSDictionary.class] ? root[@"env"] : @{};
    for (NSString *k in env) setenv(k.UTF8String, env[k].UTF8String, 0);
    for (NSDictionary *d in root[@"settings"]) {
        X2Setting *s = [X2Setting new];
        s.env = d[@"env"]; s.kind = d[@"kind"]; s.section = d[@"section"]; s.label = d[@"label"];
        s.note = d[@"note"]; s.def = d[@"default"]; s.on = d[@"on"]; s.off = d[@"off"]; s.options = d[@"options"];
        s.min = [d[@"min"] doubleValue]; s.max = [d[@"max"] doubleValue]; s.step = [d[@"step"] doubleValue];
        s.file = d[@"file"]; s.keys = d[@"keys"];
        s.fixed = getenv(s.env.UTF8String) != NULL;
        [list addObject:s];
    }
    /* Tested defaults for small devices (launcher.json "device_defaults",
     * smallest memory first): the first entry this device fits replaces them. */
    double gb = (double)NSProcessInfo.processInfo.physicalMemory / (1024.0 * 1024.0 * 1024.0);
    for (NSDictionary *dev in [root[@"device_defaults"] isKindOfClass:NSArray.class] ? root[@"device_defaults"] : @[]) {
        if (gb > [dev[@"max_memory_gb"] doubleValue]) continue;
        NSDictionary<NSString *, NSString *> *defs = dev[@"defaults"];
        for (X2Setting *s in list) if (defs[s.env]) s.def = defs[s.env];
        fprintf(stderr, "x2 launcher: %.1f GiB device: defaults for <= %g GB\n", gb, [dev[@"max_memory_gb"] doubleValue]);
        break;
    }
    return list;
}

/* Current values: the environment's for a fixed setting, else the saved
 * choice (if the game still offers it), else the tested default. */
static NSMutableDictionary<NSString *, NSString *> *initial_values(NSArray<X2Setting *> *settings)
{
    const char *saved_env = getenv("X2_SAVED_CHOICES");
    BOOL use_saved = !(saved_env && !strcmp(saved_env, "0"));
    NSMutableDictionary *values = [NSMutableDictionary dictionary];
    for (X2Setting *s in settings) {
        if (s.fixed) { values[s.env] = @(getenv(s.env.UTF8String)); continue; }
        id saved = use_saved ? [NSUserDefaults.standardUserDefaults objectForKey:saved_key(s)] : nil;
        values[s.env] = [saved isKindOfClass:NSString.class] && [s accepts:saved] ? saved : s.def;
    }
    return values;
}

/* Writes the chosen values into one of the game's config files before the
 * game reads it: <header>CRLF<root><name>value</name>CRLF...</root>CRLF, one
 * level of elements, as Windows games write it (tools/shell_settings.py).
 * Elements the shell does not set keep what the file has -- the game may
 * write more than the template lists -- and a missing file, or one that is
 * not in this layout, is made from the template. */
static void write_config_file(NSDictionary *f, NSArray<X2Setting *> *settings, NSDictionary<NSString *, NSString *> *values)
{
    NSMutableArray<NSArray<NSString *> *> *pairs = [NSMutableArray array];
    NSDictionary<NSString *, NSString *> *fixed = f[@"set"];
    for (NSString *k in fixed) [pairs addObject:@[k, fixed[k]]];
    for (X2Setting *s in settings) {
        if (![s.file isEqualToString:f[@"id"]] || !s.keys.count) continue;
        NSString *v = values[s.env];
        /* several elements: the value's "x"-separated parts in turn (1280x720 -> width, height) */
        NSArray<NSString *> *parts = s.keys.count > 1 ? [v componentsSeparatedByString:@"x"] : @[v];
        for (NSUInteger i = 0; i < s.keys.count; i++) [pairs addObject:@[s.keys[i], parts[i % parts.count]]];
    }
    NSString *docs = NSSearchPathForDirectoriesInDomains(NSDocumentDirectory, NSUserDomainMask, YES).firstObject;
    NSString *path = [docs stringByAppendingPathComponent:f[@"path"]];
    BOOL utf16 = [f[@"encoding"] isEqualToString:@"utf-16le"];
    NSString *root = f[@"root"], *close = [NSString stringWithFormat:@"</%@>", root];

    NSData *old = [NSData dataWithContentsOfFile:path];
    NSString *text = nil;
    if (old.length >= 2 && ((const uint8_t *)old.bytes)[0] == 0xff && ((const uint8_t *)old.bytes)[1] == 0xfe)
        text = [[NSString alloc] initWithData:old encoding:NSUTF16StringEncoding];
    else if (old)
        text = [[NSString alloc] initWithData:old encoding:utf16 ? NSUTF16LittleEndianStringEncoding : NSUTF8StringEncoding];
    BOOL made = !text || [text rangeOfString:close].location == NSNotFound;
    NSMutableString *out;
    if (made) {
        out = [NSMutableString stringWithFormat:@"%@\r\n<%@>", f[@"header"], root];
        for (NSArray<NSString *> *p in f[@"template"]) [out appendFormat:@"<%@>%@</%@>\r\n", p[0], p[1], p[0]];
        [out appendFormat:@"%@\r\n", close];
    } else out = [text mutableCopy];

    NSMutableString *log = [NSMutableString string];
    for (NSArray<NSString *> *p in pairs) {
        NSString *name = [NSRegularExpression escapedPatternForString:p[0]];
        NSRegularExpression *re = [NSRegularExpression regularExpressionWithPattern:
            [NSString stringWithFormat:@"<%@>[^<]*</%@>", name, name] options:0 error:NULL];
        NSTextCheckingResult *m = [re firstMatchInString:out options:0 range:NSMakeRange(0, out.length)];
        NSString *element = [NSString stringWithFormat:@"<%@>%@</%@>", p[0], p[1], p[0]];
        if (m) [out replaceCharactersInRange:m.range withString:element];
        else [out insertString:[element stringByAppendingString:@"\r\n"]
                       atIndex:[out rangeOfString:close options:NSBackwardsSearch].location];
        [log appendFormat:@" %@=%@", p[0], p[1]];
    }
    if (!made && [out isEqualToString:text]) {
        fprintf(stderr, "x2 launcher: %s unchanged\n", [f[@"path"] UTF8String]);
        return;
    }
    NSData *data = [out dataUsingEncoding:utf16 ? NSUTF16LittleEndianStringEncoding : NSUTF8StringEncoding];
    NSError *err = nil;
    [NSFileManager.defaultManager createDirectoryAtPath:path.stringByDeletingLastPathComponent
                            withIntermediateDirectories:YES attributes:nil error:NULL];
    if (![data writeToFile:path options:NSDataWritingAtomic error:&err])
        fprintf(stderr, "x2 launcher: cannot write %s: %s\n", path.UTF8String, err.localizedDescription.UTF8String);
    else
        fprintf(stderr, "x2 launcher: %s %s:%s\n", made ? "made" : "wrote", [f[@"path"] UTF8String], log.UTF8String);
}

/* Into the environment before the game starts.  Only a choice that differs
 * from the tested default is stored, so a setting left at its default
 * follows the defaults of a later build. */
static void apply(NSArray<X2Setting *> *settings, NSDictionary<NSString *, NSString *> *values, BOOL save)
{
    NSUserDefaults *ud = NSUserDefaults.standardUserDefaults;
    for (X2Setting *s in settings) {
        if (s.fixed) continue;
        NSString *v = values[s.env];
        setenv(s.env.UTF8String, v.UTF8String, 1);
        if (save) {
            if ([s isDefault:v]) [ud removeObjectForKey:saved_key(s)];
            else [ud setObject:v forKey:saved_key(s)];
        }
        fprintf(stderr, "x2 launcher: %s=%s%s\n", s.env.UTF8String, v.UTF8String, [s isDefault:v] ? "" : " (chosen)");
    }
    for (NSDictionary *f in g_files) write_config_file(f, settings, values);
}

@interface X2LauncherController : UITableViewController
@property(nonatomic, copy) NSArray<X2Setting *> *settings;
@property(nonatomic, copy) NSArray<NSString *> *sections;
@property(nonatomic, strong) NSMutableDictionary<NSString *, NSString *> *values;
@property(nonatomic, copy) void (^start)(void);
@property(nonatomic, strong) X2Data *data;              /* the first section, or nil */
@property(nonatomic, strong) UIButton *playButton;
@end

@implementation X2LauncherController
/* The game's data comes first: its state and, while it is missing, how to bring it here. */
- (NSInteger)dataRows { return self.data.present || self.data.busy ? 1 : 3; }
- (UITableViewCell *)dataCell:(NSInteger)row
{
    UITableViewCell *cell = [[UITableViewCell alloc] initWithStyle:row ? UITableViewCellStyleDefault : UITableViewCellStyleSubtitle reuseIdentifier:nil];
    cell.selectionStyle = UITableViewCellSelectionStyleNone;
    cell.textLabel.numberOfLines = 0;
    if (row == 0) {
        cell.textLabel.text = x2_text(@"游戏数据", @"Game data");
        cell.detailTextLabel.text = self.data.problem;
        cell.detailTextLabel.textColor = UIColor.systemOrangeColor;
        cell.detailTextLabel.numberOfLines = 0;
        if (self.data.busy) {
            UIProgressView *bar = [[UIProgressView alloc] initWithProgressViewStyle:UIProgressViewStyleDefault];
            bar.frame = CGRectMake(0, 0, 200, 4);
            bar.progress = self.data.progress;
            cell.accessoryView = bar;
            cell.detailTextLabel.text = self.data.status;
            cell.detailTextLabel.textColor = UIColor.secondaryLabelColor;
        } else {
            UILabel *state = [UILabel new];
            state.text = self.data.status;
            state.textColor = self.data.present ? UIColor.systemGreenColor : UIColor.systemOrangeColor;
            [state sizeToFit];
            cell.accessoryView = state;
        }
    } else if (row == 1) {
        cell.textLabel.text = X2Data.guide;
        cell.textLabel.font = [UIFont preferredFontForTextStyle:UIFontTextStyleSubheadline];
        cell.textLabel.textColor = UIColor.secondaryLabelColor;
    } else {
        cell.textLabel.text = x2_text(@"打开游戏文件夹", @"Open the game's folder");
        cell.textLabel.textColor = UIColor.systemBlueColor;
        cell.selectionStyle = UITableViewCellSelectionStyleDefault;
    }
    return cell;
}
- (void)dataChanged
{
    NSIndexPath *first = [NSIndexPath indexPathForRow:0 inSection:0];
    UITableViewCell *cell = [self.tableView cellForRowAtIndexPath:first];
    if (self.data.busy && [cell.accessoryView isKindOfClass:UIProgressView.class]) {
        ((UIProgressView *)cell.accessoryView).progress = self.data.progress;
        cell.detailTextLabel.text = self.data.status;
    } else [self.tableView reloadSections:[NSIndexSet indexSetWithIndex:0] withRowAnimation:UITableViewRowAnimationNone];
    self.playButton.enabled = self.navigationItem.rightBarButtonItem.enabled = !self.data.busy;
}
/* Settings start after the data's section. */
- (NSInteger)firstSection { return self.data ? 1 : 0; }
- (NSArray<X2Setting *> *)rowsIn:(NSInteger)section
{
    NSString *name = self.sections[section];
    NSMutableArray *rows = [NSMutableArray array];
    for (X2Setting *s in self.settings) if ([s.section isEqualToString:name]) [rows addObject:s];
    return rows;
}
- (void)viewDidLoad
{
    [super viewDidLoad];
    NSMutableArray *sections = [NSMutableArray array];
    for (X2Setting *s in self.settings) if (![sections containsObject:s.section]) [sections addObject:s.section];
    self.sections = sections;
    self.data = X2Data.dataOfProgram;
    __weak X2LauncherController *weak = self;
    self.data.changed = ^{ [weak dataChanged]; };
    [self.data watch];
    self.title = [NSBundle.mainBundle objectForInfoDictionaryKey:@"CFBundleDisplayName"] ?: @"x2ios";
    self.navigationItem.rightBarButtonItem = [[UIBarButtonItem alloc] initWithTitle:@"Play"
        style:UIBarButtonItemStyleDone target:self action:@selector(play)];

    UIButton *play = [UIButton buttonWithType:UIButtonTypeSystem];
    UIButtonConfiguration *c = [UIButtonConfiguration filledButtonConfiguration];
    c.title = @"Play"; c.cornerStyle = UIButtonConfigurationCornerStyleLarge;
    c.buttonSize = UIButtonConfigurationSizeLarge;
    play.configuration = c;
    self.playButton = play;
    [play addTarget:self action:@selector(play) forControlEvents:UIControlEventPrimaryActionTriggered];
    UIView *footer = [[UIView alloc] initWithFrame:CGRectMake(0, 0, 320, 96)];
    play.translatesAutoresizingMaskIntoConstraints = NO;
    [footer addSubview:play];
    [NSLayoutConstraint activateConstraints:@[
        [play.centerXAnchor constraintEqualToAnchor:footer.centerXAnchor],
        [play.centerYAnchor constraintEqualToAnchor:footer.centerYAnchor],
        [play.widthAnchor constraintEqualToConstant:280],
    ]];
    self.tableView.tableFooterView = footer;
}
- (NSInteger)numberOfSectionsInTableView:(UITableView *)tv { return self.firstSection + self.sections.count + 1; }
- (NSInteger)tableView:(UITableView *)tv numberOfRowsInSection:(NSInteger)section
{
    if (section < self.firstSection) return self.dataRows;
    section -= self.firstSection;
    return section < (NSInteger)self.sections.count ? (NSInteger)[self rowsIn:section].count : 1;
}
- (NSString *)tableView:(UITableView *)tv titleForHeaderInSection:(NSInteger)section
{
    if (section < self.firstSection) return nil;
    section -= self.firstSection;
    return section < (NSInteger)self.sections.count ? self.sections[section] : nil;
}
- (NSString *)tableView:(UITableView *)tv titleForFooterInSection:(NSInteger)section
{
    if (section < self.firstSection) return self.data.present ? nil : x2_text(@"解压期间，资源包与解压后的文件同时占用空间，请预留足够容量。", @"While extracting, the package and the extracted files both take up storage.");
    section -= self.firstSection;
    if (section != (NSInteger)self.sections.count) return nil;
    return @"Greyed-out settings are set by Documents/x2_env.txt. Your changes are kept for the next start; settings you leave alone follow the tested defaults of newer builds.";
}
- (UITableViewCell *)tableView:(UITableView *)tv cellForRowAtIndexPath:(NSIndexPath *)ip
{
    if (ip.section < self.firstSection) return [self dataCell:ip.row];
    ip = [NSIndexPath indexPathForRow:ip.row inSection:ip.section - self.firstSection];
    UITableViewCell *cell = [[UITableViewCell alloc] initWithStyle:UITableViewCellStyleSubtitle reuseIdentifier:nil];
    cell.selectionStyle = UITableViewCellSelectionStyleNone;
    if (ip.section == (NSInteger)self.sections.count) {
        cell.textLabel.text = @"Reset to tested defaults";
        cell.textLabel.textColor = UIColor.systemRedColor;
        cell.selectionStyle = UITableViewCellSelectionStyleDefault;
        return cell;
    }
    X2Setting *s = [self rowsIn:ip.section][ip.row];
    NSString *v = self.values[s.env];
    cell.textLabel.text = s.label;
    cell.detailTextLabel.text = s.fixed ? [NSString stringWithFormat:@"x2_env.txt: %@", v] : s.note;
    cell.detailTextLabel.textColor = UIColor.secondaryLabelColor;
    cell.detailTextLabel.numberOfLines = 0;
    UIControl *control;
    if ([s.kind isEqualToString:@"toggle"]) {
        UISwitch *sw = [UISwitch new];
        sw.on = [v isEqualToString:s.on];
        [sw addAction:[UIAction actionWithHandler:^(UIAction *a) {
            self.values[s.env] = ((UISwitch *)a.sender).on ? s.on : s.off;
        }] forControlEvents:UIControlEventValueChanged];
        control = sw;
    } else if ([s.kind isEqualToString:@"choice"]) {
        NSMutableArray *titles = [NSMutableArray array];
        for (NSArray<NSString *> *o in s.options) [titles addObject:o[1]];
        UISegmentedControl *seg = [[UISegmentedControl alloc] initWithItems:titles];
        for (NSUInteger i = 0; i < s.options.count; i++) if ([s.options[i][0] isEqualToString:v]) seg.selectedSegmentIndex = i;
        [seg addAction:[UIAction actionWithHandler:^(UIAction *a) {
            self.values[s.env] = s.options[((UISegmentedControl *)a.sender).selectedSegmentIndex][0];
        }] forControlEvents:UIControlEventValueChanged];
        [seg sizeToFit];
        control = seg;
    } else {
        __weak UITableViewCell *weakCell = cell;
        UISlider *slider = [[UISlider alloc] initWithFrame:CGRectMake(0, 0, 200, 31)];
        slider.minimumValue = s.min; slider.maximumValue = s.max; slider.value = v.doubleValue;
        [slider addAction:[UIAction actionWithHandler:^(UIAction *a) {
            UISlider *sl = (UISlider *)a.sender;
            double x = s.step > 0 ? s.min + round((sl.value - s.min) / s.step) * s.step : sl.value;
            sl.value = x;
            self.values[s.env] = [NSString stringWithFormat:@"%g", x];
            weakCell.detailTextLabel.text = self.values[s.env];
        }] forControlEvents:UIControlEventValueChanged];
        control = slider;
    }
    control.enabled = !s.fixed;
    cell.accessoryView = control;
    cell.textLabel.enabled = !s.fixed;
    return cell;
}
- (void)tableView:(UITableView *)tv didSelectRowAtIndexPath:(NSIndexPath *)ip
{
    [tv deselectRowAtIndexPath:ip animated:YES];
    if (ip.section < self.firstSection) { if (ip.row == 2) [X2Data openFolder]; return; }
    if (ip.section - self.firstSection != (NSInteger)self.sections.count) return;
    for (X2Setting *s in self.settings) if (!s.fixed) self.values[s.env] = s.def;
    fprintf(stderr, "x2 launcher: settings reset to the tested defaults\n");
    [tv reloadData];
}
- (void)play
{
    if (self.data.busy) return;
    if (!self.data || self.data.present) { [self begin]; return; }
    UIAlertController *ask = [UIAlertController alertControllerWithTitle:x2_text(@"尚未导入游戏数据", @"The game's data is missing")
        message:x2_text(@"缺少数据时游戏可能无法启动。", @"The game may not start without it.") preferredStyle:UIAlertControllerStyleAlert];
    [ask addAction:[UIAlertAction actionWithTitle:x2_text(@"返回导入", @"Back") style:UIAlertActionStyleCancel handler:nil]];
    [ask addAction:[UIAlertAction actionWithTitle:x2_text(@"仍然启动", @"Start anyway") style:UIAlertActionStyleDefault
                                          handler:^(UIAlertAction *a) { (void)a; [self begin]; }]];
    [self presentViewController:ask animated:YES completion:nil];
}
- (void)begin
{
    [self.data stop];
    apply(self.settings, self.values, YES);
    void (^start)(void) = self.start;
    self.start = nil;
    if (start) start();
}
@end

void x2_launcher_run(UIWindow *window, void (^start)(void))
{
    NSArray<X2Setting *> *settings = load_settings();
    NSMutableDictionary *values = initial_values(settings);
    const char *show = getenv("X2_LAUNCHER");
    BOOL needs_data = [NSBundle.mainBundle pathForResource:@"data" ofType:@"json" inDirectory:@"x2"] != nil;
    if ((!settings.count && !needs_data) || (show && !strcmp(show, "0"))) {
        apply(settings, values, NO);
        start();
        return;
    }
    X2LauncherController *vc = [[X2LauncherController alloc] initWithStyle:UITableViewStyleInsetGrouped];
    vc.settings = settings; vc.values = values; vc.start = start;
    UINavigationController *nav = [[UINavigationController alloc] initWithRootViewController:vc];
    nav.navigationBar.prefersLargeTitles = YES;
    nav.overrideUserInterfaceStyle = UIUserInterfaceStyleDark;
    window.rootViewController = nav;
    x2_notice_cover(nav.view);
    [window makeKeyAndVisible];
}
