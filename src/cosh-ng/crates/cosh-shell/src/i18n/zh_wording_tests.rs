use crate::config::Language;
use crate::i18n::{I18n, MessageId};

#[test]
fn zh_catalog_uses_one_word_for_compose() {
    let zh = I18n::new(Language::ZhCn);
    for id in MessageId::ALL {
        let value = zh.t(*id);
        assert!(!value.contains("组稿"), "{id:?} still uses 组稿: {value}");
    }

    for id in [
        MessageId::HelpFooter,
        MessageId::PromptSoftNewlineTip,
        MessageId::HelpSummaryAgent,
    ] {
        assert!(zh.t(id).contains("编写"), "{id:?} must use 编写");
    }
    assert!(
        zh.t(MessageId::HelpFooter)
            .contains("运行 cosh guide 打开配置向导与使用入门。"),
        "HelpFooter must retain the guide sentence"
    );
}
