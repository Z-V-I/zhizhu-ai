import json, sys
sys.path.insert(0, "/app")
from app import mg


def show(title, obj):
    print("=== " + title)
    print(json.dumps(obj, ensure_ascii=False, default=str)[:3000])


show("messages.model", list(mg.col("messages").aggregate([{"$group": {"_id": "$model", "n": {"$sum": 1}, "tok": {"$sum": "$tokenCount"}}}])))
show("messages keys", list(mg.col("messages").aggregate([{"$sample": {"size": 2}}])))
show("conversations.model", list(mg.col("conversations").aggregate([{"$group": {"_id": "$model", "n": {"$sum": 1}}}])))
show("conversations keys", list(mg.col("conversations").aggregate([{"$sample": {"size": 2}}])))
show("recent convs", list(mg.col("conversations").find({}, {"conversationId": 1, "title": 1, "model": 1, "agent_id": 1, "updatedAt": 1}).sort("updatedAt", -1).limit(5)))
# 每个会话最后一条消息的模型
last = list(mg.col("messages").aggregate([
    {"$match": {"isCreatedByUser": {"$ne": True}}},
    {"$sort": {"createdAt": -1}},
    {"$group": {"_id": "$conversationId", "model": {"$first": "$model"}, "at": {"$first": "$createdAt"}}},
    {"$limit": 10},
]))
show("last assistant model per conv", last)
show("sessions sample", list(mg.col("sessions").find({}).limit(2)))
