#import "x2_notice.h"

enum { ROW = 16, FONT = 13 };       /* rows all but touch: the text is meant to be in the way */

#pragma clang diagnostic ignored "-Wc23-extensions"
static const char k_text[] = {
#embed "../notice.txt"
};
_Static_assert(sizeof k_text > 200, "host/notice.txt must hold the notice");

/* Two rows of the text, the second shifted by half its length, repeating without a seam in both directions. */
static UIImage *tile(UIColor *color, UIColor *back)
{
    NSString *text = [[NSString alloc] initWithBytes:k_text length:sizeof k_text encoding:NSUTF8StringEncoding];
    text = [[text componentsSeparatedByCharactersInSet:NSCharacterSet.newlineCharacterSet] componentsJoinedByString:@"\u3000"];
    NSDictionary *style = @{ NSFontAttributeName: [UIFont systemFontOfSize:FONT weight:UIFontWeightMedium], NSForegroundColorAttributeName: color };
    CGFloat width = ceil([text sizeWithAttributes:style].width);
    UIGraphicsImageRendererFormat *format = [UIGraphicsImageRendererFormat preferredFormat];
    format.preferredRange = UIGraphicsImageRendererFormatRangeStandard;
    UIGraphicsImageRenderer *r = [[UIGraphicsImageRenderer alloc] initWithSize:CGSizeMake(width, 2 * ROW) format:format];
    return [r imageWithActions:^(UIGraphicsImageRendererContext *c) {
        if (back) { [back setFill]; [c fillRect:CGRectMake(0, 0, width, 2 * ROW)]; }
        [text drawAtPoint:CGPointMake(0, 0) withAttributes:style];
        [text drawAtPoint:CGPointMake(-width / 2, ROW) withAttributes:style];
        [text drawAtPoint:CGPointMake(width / 2, ROW) withAttributes:style];
    }];
}

uint8_t *x2_notice_tile(uint32_t *w, uint32_t *h, float *scale)
{
    UIImage *image = tile(UIColor.whiteColor, UIColor.blackColor);
    size_t width = CGImageGetWidth(image.CGImage), height = CGImageGetHeight(image.CGImage);
    uint8_t *gray = calloc(width, height), *out = malloc(2 * width * height);
    CGColorSpaceRef space = CGColorSpaceCreateDeviceGray();
    CGContextRef c = gray ? CGBitmapContextCreate(gray, width, height, 8, width, space, kCGImageAlphaNone) : NULL;
    CGColorSpaceRelease(space);
    if (!c || !out) { free(gray); free(out); CGContextRelease(c); return NULL; }
    CGContextDrawImage(c, CGRectMake(0, 0, width, height), image.CGImage);
    CGContextRelease(c);
    for (size_t i = 0; i < width * height; i++) { out[2 * i] = gray[i]; out[2 * i + 1] = 255; }
    free(gray);
    *w = (uint32_t)width; *h = (uint32_t)height; *scale = (float)image.scale;
    return out;
}

@interface X2NoticeView : UIView
@property(nonatomic, strong) UIView *rows;
@end
@implementation X2NoticeView
- (void)layoutSubviews
{
    [super layoutSubviews];
    CGFloat side = ceil(hypot(self.bounds.size.width, self.bounds.size.height));     /* covers the corners at any angle */
    self.rows.bounds = CGRectMake(0, 0, side, side);
    self.rows.center = CGPointMake(CGRectGetMidX(self.bounds), CGRectGetMidY(self.bounds));
}
@end

void x2_notice_cover(UIView *under)
{
    X2NoticeView *view = [[X2NoticeView alloc] initWithFrame:under.bounds];
    view.autoresizingMask = UIViewAutoresizingFlexibleWidth | UIViewAutoresizingFlexibleHeight;
    view.userInteractionEnabled = NO;
    view.clipsToBounds = YES;
    view.layer.zPosition = 2000;
    view.rows = [UIView new];
    /* both kinds of screen follow the light and dark appearance */
    UIColor *light = [UIColor colorWithPatternImage:tile([UIColor colorWithWhite:0.92 alpha:0.11], nil)];
    UIColor *dark = [UIColor colorWithPatternImage:tile([UIColor colorWithWhite:0 alpha:0.11], nil)];
    view.rows.backgroundColor = [UIColor colorWithDynamicProvider:^(UITraitCollection *t) {
        return t.userInterfaceStyle == UIUserInterfaceStyleLight ? dark : light;
    }];
    view.rows.transform = CGAffineTransformMakeRotation(-16 * M_PI / 180);
    [view addSubview:view.rows];
    [under addSubview:view];
}
