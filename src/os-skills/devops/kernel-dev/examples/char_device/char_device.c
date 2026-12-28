/* char_device - Character Device Kernel Module for Alinux4 */
#include <linux/init.h>
#include <linux/module.h>
#include <linux/kernel.h>
#include <linux/fs.h>
#include <linux/cdev.h>
#include <linux/device.h>
#include <linux/errno.h>
#include <linux/mutex.h>
#include <linux/string.h>
#include <linux/uaccess.h>
#include <linux/version.h>

#define DEVICE_NAME "chardev"
#define CLASS_NAME "chardev_class"
#define BUFFER_SIZE 256

MODULE_LICENSE("GPL");
MODULE_AUTHOR("Alinux4 Kernel Dev");
MODULE_DESCRIPTION("char_device: A simple character device module for alnx4");
MODULE_VERSION("0.1");

/* Device variables */
static dev_t dev_number;
static struct cdev char_cdev;
static struct class *char_class;
static struct device *char_device;
static DEFINE_MUTEX(message_lock);
static char message_buffer[BUFFER_SIZE] = "Hello from char_device!";
static size_t message_size = sizeof("Hello from char_device!") - 1;

/* Function prototypes */
static int chardev_open(struct inode *inode, struct file *file);
static int chardev_release(struct inode *inode, struct file *file);
static ssize_t chardev_read(struct file *file, char __user *buf, size_t count, loff_t *offset);
static ssize_t chardev_write(struct file *file, const char __user *buf, size_t count, loff_t *offset);

/* File operations structure */
static struct file_operations fops = {
    .owner = THIS_MODULE,
    .open = chardev_open,
    .release = chardev_release,
    .read = chardev_read,
    .write = chardev_write,
};

/* Open function */
static int chardev_open(struct inode *inode, struct file *file)
{
    printk(KERN_INFO "char_device: Device opened\n");
    return 0;
}

/* Release function */
static int chardev_release(struct inode *inode, struct file *file)
{
    printk(KERN_INFO "char_device: Device closed\n");
    return 0;
}

/* Read function */
static ssize_t chardev_read(struct file *file, char __user *buf, size_t count, loff_t *offset)
{
    char tmp[BUFFER_SIZE];
    size_t available;
    size_t bytes_to_read;
    loff_t pos;

    if (!offset || *offset < 0) {
        return -EINVAL;
    }

    if (count == 0) {
        return 0;
    }

    if (mutex_lock_interruptible(&message_lock) != 0) {
        return -ERESTARTSYS;
    }

    pos = *offset;
    if ((unsigned long long)pos >= (unsigned long long)message_size) {
        mutex_unlock(&message_lock);
        return 0;
    }

    available = message_size - (size_t)pos;
    bytes_to_read = count < available ? count : available;
    memcpy(tmp, message_buffer + (size_t)pos, bytes_to_read);
    mutex_unlock(&message_lock);

    if (copy_to_user(buf, tmp, bytes_to_read) != 0) {
        return -EFAULT;
    }

    *offset = pos + (loff_t)bytes_to_read;

    printk(KERN_INFO "char_device: Sent %zu bytes to user\n", bytes_to_read);
    return (ssize_t)bytes_to_read;
}

/* Replace the stored message and restart reads at its beginning. */
static void chardev_replace_message(const char *data, size_t length, loff_t *offset)
{
    if (length > 0) {
        memcpy(message_buffer, data, length);
    }
    message_buffer[length] = '\0';
    message_size = length;
    *offset = 0;
}

/* Write function */
static ssize_t chardev_write(struct file *file, const char __user *buf, size_t count, loff_t *offset)
{
    char tmp[BUFFER_SIZE];
    size_t bytes_to_write;

    if (!offset || *offset < 0) {
        return -EINVAL;
    }

    bytes_to_write = count < (size_t)(BUFFER_SIZE - 1) ? count : (size_t)(BUFFER_SIZE - 1);
    if (bytes_to_write > 0) {
        if (copy_from_user(tmp, buf, bytes_to_write) != 0) {
            return -EFAULT;
        }
    }

    if (mutex_lock_interruptible(&message_lock) != 0) {
        return -ERESTARTSYS;
    }

    chardev_replace_message(tmp, bytes_to_write, offset);
    mutex_unlock(&message_lock);

    printk(KERN_INFO "char_device: Received %zu bytes from user\n", bytes_to_write);
    return (ssize_t)bytes_to_write;
}

/* Module initialization */
static int __init char_device_init(void)
{
    int ret;
    
    printk(KERN_INFO "char_device: Initializing character device (alnx4)\n");
    
    /* Allocate major number dynamically */
    ret = alloc_chrdev_region(&dev_number, 0, 1, DEVICE_NAME);
    if (ret < 0) {
        printk(KERN_ERR "char_device: Failed to allocate major number\n");
        return ret;
    }
    printk(KERN_INFO "char_device: Registered with major %d, minor %d\n", 
           MAJOR(dev_number), MINOR(dev_number));
    
    /* Initialize cdev */
    cdev_init(&char_cdev, &fops);
    char_cdev.owner = THIS_MODULE;
    
    /* Add cdev to kernel */
    ret = cdev_add(&char_cdev, dev_number, 1);
    if (ret < 0) {
        printk(KERN_ERR "char_device: Failed to add cdev\n");
        unregister_chrdev_region(dev_number, 1);
        return ret;
    }
    
    /* Create device class */
#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 4, 0)
    char_class = class_create(CLASS_NAME);
#else
    char_class = class_create(THIS_MODULE, CLASS_NAME);
#endif
    if (IS_ERR(char_class)) {
        printk(KERN_ERR "char_device: Failed to create device class\n");
        cdev_del(&char_cdev);
        unregister_chrdev_region(dev_number, 1);
        return PTR_ERR(char_class);
    }
    
    /* Create device */
    char_device = device_create(char_class, NULL, dev_number, NULL, DEVICE_NAME);
    if (IS_ERR(char_device)) {
        printk(KERN_ERR "char_device: Failed to create device\n");
        class_destroy(char_class);
        cdev_del(&char_cdev);
        unregister_chrdev_region(dev_number, 1);
        return PTR_ERR(char_device);
    }
    
    printk(KERN_INFO "char_device: Device created at /dev/%s\n", DEVICE_NAME);
    return 0;
}

/* Module exit */
static void __exit char_device_exit(void)
{
    printk(KERN_INFO "char_device: Cleaning up\n");
    device_destroy(char_class, dev_number);
    class_destroy(char_class);
    cdev_del(&char_cdev);
    unregister_chrdev_region(dev_number, 1);
    printk(KERN_INFO "char_device: Module unloaded\n");
}

module_init(char_device_init);
module_exit(char_device_exit);
