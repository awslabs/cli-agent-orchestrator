// `make dev` serves the same '@kirocrew/app-sdk/ui' stub the component tests use, so the two cannot
// drift (test_cao_shelf_dev_server.py checks this file). esbuild compiles the TSX with the App's ui/tsconfig.json.
export * from "../../../../../../../../apps/cao-shelf/kiro-crew/ui/test/sdk-stub/ui.tsx";
