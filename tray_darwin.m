// macOS menu-bar status item for Abalone (no app-delegate changes, so Wails keeps working).
#import <Cocoa/Cocoa.h>
#include "_cgo_export.h"

@interface AbaloneTrayTarget : NSObject
- (void)show:(id)sender;
- (void)quit:(id)sender;
@end

@implementation AbaloneTrayTarget
- (void)show:(id)sender { goTrayShow(); }
- (void)quit:(id)sender { goTrayQuit(); }
@end

static NSStatusItem *abItem = nil;
static AbaloneTrayTarget *abTarget = nil;
static NSMenuItem *abLine1 = nil, *abLine2 = nil;

static NSColor *abColor(int c) {
    switch (c) {
    case 1: return [NSColor systemGreenColor];
    case 2: return [NSColor systemYellowColor];
    case 3: return [NSColor systemRedColor];
    default: return [NSColor secondaryLabelColor];
    }
}

// All AppKit work happens on the main thread.
void abTrayInitC(void) {
    dispatch_async(dispatch_get_main_queue(), ^{
        if (abItem) return;
        abTarget = [AbaloneTrayTarget new];
        abItem = [[NSStatusBar systemStatusBar] statusItemWithLength:NSVariableStatusItemLength];
        NSMenu *m = [NSMenu new];
        m.autoenablesItems = NO;
        abLine1 = [[NSMenuItem alloc] initWithTitle:@"Abalone" action:nil keyEquivalent:@""];
        abLine1.enabled = NO;
        abLine2 = [[NSMenuItem alloc] initWithTitle:@"" action:nil keyEquivalent:@""];
        abLine2.enabled = NO;
        [m addItem:abLine1];
        [m addItem:abLine2];
        [m addItem:[NSMenuItem separatorItem]];
        NSMenuItem *show = [[NSMenuItem alloc] initWithTitle:@"Show Abalone" action:@selector(show:) keyEquivalent:@""];
        show.target = abTarget;
        [m addItem:show];
        NSMenuItem *quit = [[NSMenuItem alloc] initWithTitle:@"Quit Abalone" action:@selector(quit:) keyEquivalent:@""];
        quit.target = abTarget;
        [m addItem:quit];
        abItem.menu = m;
        abItem.button.title = @"◌ Abalone";
    });
}

void abTraySetC(const char *dot, const char *title, int color, const char *l1, const char *l2) {
    NSString *d = [NSString stringWithUTF8String:dot];
    NSString *t = [NSString stringWithUTF8String:title];
    NSString *s1 = [NSString stringWithUTF8String:l1];
    NSString *s2 = [NSString stringWithUTF8String:l2];
    dispatch_async(dispatch_get_main_queue(), ^{
        if (!abItem) return;
        NSFont *f = [NSFont monospacedDigitSystemFontOfSize:12 weight:NSFontWeightSemibold];
        NSMutableAttributedString *a = [[NSMutableAttributedString alloc]
            initWithString:[d stringByAppendingString:@" "]
                attributes:@{NSForegroundColorAttributeName: abColor(color), NSFontAttributeName: f}];
        [a appendAttributedString:[[NSAttributedString alloc] initWithString:t attributes:@{NSFontAttributeName: f}]];
        abItem.button.attributedTitle = a;
        abLine1.title = s1;
        abLine2.title = s2;
        abLine2.hidden = (s2.length == 0);
    });
}
