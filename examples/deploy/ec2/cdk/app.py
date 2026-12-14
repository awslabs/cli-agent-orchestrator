from aws_cdk import App
from cao_box_stack import CaoBoxStack

app = App(analytics_reporting=False)
CaoBoxStack(app, "CaoBox")
app.synth()
