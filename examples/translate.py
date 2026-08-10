import re

translations = {
    "Kronos股票预测系统": "Kronos Stock Prediction System",
    "基于Kronos模型的多维度股票价格预测系统": "Multi-dimensional Stock Price Prediction System based on Kronos Model",
    "股票参数设置": "Stock Parameters Settings",
    "股票代码:": "Stock Code:",
    "股票名称:": "Stock Name:",
    "预测天数:": "Prediction Days:",
    "历史年限:": "Historical Years:",
    "目录设置": "Directory Settings",
    "数据目录:": "Data Directory:",
    "浏览": "Browse",
    "输出目录:": "Output Directory:",
    "🚀 开始预测": "🚀 Start Prediction",
    "🔄 重置": "🔄 Reset",
    "❌ 退出": "❌ Exit",
    "预测进度": "Prediction Progress",
    "等待开始预测...": "Waiting to start prediction...",
    "预测结果": "Prediction Results",
    "错误": "Error",
    "请输入股票代码": "Please enter stock code",
    "请输入股票名称": "Please enter stock name",
    "预测天数应在1-365天之间": "Prediction days should be between 1-365",
    "历史年限应在1-10年之间": "Historical years should be between 1-10",
    "请输入有效的数字": "Please enter valid numbers",
    "🎯 开始股票预测流程...": "🎯 Starting stock prediction process...",
    "✅ 预测完成！": "✅ Prediction completed!",
    "完成": "Complete",
    "预测完成！\\n图表已保存到输出目录。": "Prediction completed!\\nCharts have been saved to output directory.",
    "预测失败: ": "Prediction failed: ",
    "❌ 预测过程出现错误: ": "❌ Error during prediction: ",
    "预测过程出现错误: ": "Error during prediction: ",
    "❌ 预测失败": "❌ Prediction failed",
    "等待开始预测...": "Waiting to start prediction...",
    "步骤1: 获取股票数据...": "Step 1: Fetching stock data...",
    "步骤2: 加载Kronos模型和分词器...": "Step 2: Loading Kronos model and tokenizer...",
    "✅ 模型加载完成 - 使用Kronos-base模型": "✅ Model loaded - using Kronos-base model",
    "❌ 模型加载失败: ": "❌ Model loading failed: ",
    "⚠️ 预测功能不可用，请检查模型安装": "⚠️ Prediction feature unavailable, please check model installation",
    "步骤3: 初始化预测器...": "Step 3: Initializing predictor...",
    "✅ 预测器初始化完成": "✅ Predictor initialized",
    "步骤4: 准备股票数据...": "Step 4: Preparing stock data...",
    "步骤5: 计算预测参数...": "Step 5: Calculating prediction parameters...",
    "❌ 数据量不足，无法进行预测": "❌ Insufficient data, cannot predict",
    "步骤6: 准备输入数据...": "Step 6: Preparing input data...",
    "⚠️ 警告：只生成了": "⚠️ Warning: Only generated",
    "个交易日，少于请求的": "trading days, less than requested",
    "天": "days",
    "步骤7: 执行基": "Step 7: Executing bas"
}

with open("prediction_new_GUI.py", "r", encoding="utf-8") as f:
    content = f.read()

for zh, en in translations.items():
    content = content.replace(zh, en)

with open("prediction_new_GUI.py", "w", encoding="utf-8") as f:
    f.write(content)
print("Translation applied.")
