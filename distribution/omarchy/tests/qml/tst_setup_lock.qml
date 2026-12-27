import QtQuick
import QtTest
import "../../plugin" as Integration

TestCase {
    name: "AssistantSetupLock"
    when: windowShown
    width: 400
    height: 850
    visible: true

    Integration.AssistantPanel {
        id: panel
        anchors.fill: parent
    }
    SignalSpy { id: actions; target: panel; signalName: "actionRequested" }
    SignalSpy { id: navigation; target: panel; signalName: "navigateRequested" }

    function showReport(running, qoder, welcome) {
        panel.report = {ok: true, setup: {running: running, needs_prompt: !!welcome},
                        qoder: qoder || {}}
        actions.clear()
        navigation.clear()
        waitForRendering(panel)
    }

    function test_setup_actions_data() {
        return [
            {tag: "welcome", name: "setupButton", action: "setup", welcome: true},
            {tag: "later", name: "deferButton", action: "defer", welcome: true},
            {tag: "missing", name: "qoderButton", action: "setup-qoder"},
            {tag: "needs-config", name: "qoderButton", action: "setup-qoder",
                qoder: {installation: "compatible", configuration: "missing", enhancement: "unavailable"}},
            {tag: "launch", name: "qoderButton", action: "qoder",
                qoder: {installation: "compatible", enhancement: "configured"}},
            {tag: "cosh", name: "setupCoshButton", action: "setup-cosh", settings: true},
            {tag: "qoder", name: "setupQoderButton", action: "setup-qoder", settings: true},
            {tag: "version", name: "qoderVersionButton", action: "qoder-install", settings: true}
        ]
    }
    function test_setup_actions(data) {
        panel.page = data.settings ? "settings" : "home"
        showReport(true, data.qoder, data.welcome)
        var button = findChild(panel, data.name)
        verify(button.visible)
        verify(!button.enabled)
        mouseClick(button)
        button.Accessible.pressAction()
        compare(actions.count, 0)
        showReport(false, data.qoder, data.welcome)
        verify(button.enabled)
        mouseClick(button)
        compare(actions.count, 1)
        compare(actions.signalArguments[0][0], data.action)
        button.Accessible.pressAction()
        compare(actions.count, 2)
        compare(actions.signalArguments[1][0], data.action)
    }
    function test_lock_notice_follows_page_and_refresh() {
        panel.page = "home"
        showReport(true)
        var notice = findChild(panel, "setupRunningMessage")
        verify(!!notice, "Home should identify the setup already in progress")
        verify(notice.visible)
        compare(notice.text, "Setup is already running. Return to its terminal.")
        panel.page = "security"
        verify(!notice.visible)
        panel.page = "settings"
        verify(notice.visible)
        showReport(false)
        verify(!notice.visible)
    }
    function test_navigation_and_diagnostics_stay_available() {
        panel.page = "home"
        showReport(true, {installation: "compatible", enhancement: "unavailable"})
        mouseClick(findChild(panel, "qoderButton"))
        compare(navigation.count, 1)
        compare(navigation.signalArguments[0][0], "settings")
        mouseClick(findChild(panel, "coshButton"))
        compare(actions.count, 1)
        compare(actions.signalArguments[0][0], "cosh")
        panel.page = "settings"
        waitForRendering(panel)
        mouseClick(findChild(panel, "doctorButton"))
        compare(actions.count, 2)
        compare(actions.signalArguments[1][0], "doctor")
    }
}
