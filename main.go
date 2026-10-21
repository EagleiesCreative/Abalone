package main

import (
	"embed"
	"io/fs"
	"log"

	"github.com/wailsapp/wails/v2"
	"github.com/wailsapp/wails/v2/pkg/options"
	"github.com/wailsapp/wails/v2/pkg/options/assetserver"
	"github.com/wailsapp/wails/v2/pkg/options/mac"
	"github.com/wailsapp/wails/v2/pkg/options/windows"
)

//go:embed all:frontend/dist
var frontendFS embed.FS

// Python relay sources: used in "dev mode" (a plain `wails build` on a Mac without the
// bundled relay). CI builds ship a frozen relay next to the app instead.
//
//go:embed all:backend
var backendFS embed.FS

//go:embed build/appicon.png
var icon []byte

// Overridden by CI: -ldflags "-X main.appVersion=1.3.0"
var appVersion = "1.3.0-dev"

func main() {
	app := NewApp()
	dist, err := fs.Sub(frontendFS, "frontend/dist")
	if err != nil {
		log.Fatal(err)
	}

	titleBar := windows.RGB(17, 18, 20)
	err = wails.Run(&options.App{
		Title:            "Abalone",
		Width:            1380,
		Height:           880,
		MinWidth:         1120,
		MinHeight:        740,
		BackgroundColour: &options.RGBA{R: 14, G: 15, B: 17, A: 255},
		AssetServer: &assetserver.Options{
			Assets:  dist,
			Handler: app.proxy(),
		},
		OnStartup:     app.startup,
		OnBeforeClose: app.beforeClose,
		OnShutdown:    app.shutdown,
		Bind:          []interface{}{app},
		Mac: &mac.Options{
			TitleBar:             mac.TitleBarHiddenInset(),
			Appearance:           mac.NSAppearanceNameDarkAqua,
			WebviewIsTransparent: false,
			Preferences: &mac.Preferences{
				FullscreenEnabled: mac.Enabled,
			},
			About: &mac.AboutInfo{
				Title:   "Abalone " + appVersion,
				Message: "Drone stream relay — RTMP in, NDI / RTMP / SRT out.",
				Icon:    icon,
			},
		},
		Windows: &windows.Options{
			Theme: windows.Dark,
			CustomTheme: &windows.ThemeSettings{
				DarkModeTitleBar:         titleBar,
				DarkModeTitleBarInactive: titleBar,
				DarkModeTitleText:        windows.RGB(236, 236, 238),
				DarkModeBorder:           titleBar,
			},
			DisablePinchZoom: true,
		},
	})
	if err != nil {
		log.Fatal(err)
	}
}
