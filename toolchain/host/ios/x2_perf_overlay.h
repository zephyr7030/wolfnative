#ifndef X2_PERF_OVERLAY_H
#define X2_PERF_OVERLAY_H

#import <UIKit/UIKit.h>

void x2_perf_overlay_start(UIView *view, NSString *documents, BOOL hasMetal, BOOL touchPad);
/* The in-game menu's switch for the performance view. */
BOOL x2_perf_overlay_available(void);
BOOL x2_perf_overlay_shown(void);
void x2_perf_overlay_show(BOOL show);

#endif
